#[path = "search/compact.rs"]
mod compact;
#[cfg(target_os = "linux")]
#[path = "search/delta.rs"]
mod delta;
#[cfg(target_os = "linux")]
#[path = "search/sqlite_cache.rs"]
mod sqlite_cache;
#[cfg(target_os = "linux")]
#[path = "search/sqlite_ops.rs"]
pub(crate) mod sqlite_ops;

use std::{
    cmp::Ordering,
    collections::{BinaryHeap, HashSet},
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    process::Command,
};

const CHUNK_LINES: usize = 20;
const SNIPPET_MAX: usize = 600;
const CACHE_DIR: &str = "code-bm25-mcp";

#[derive(Debug, serde::Deserialize, serde::Serialize)]
pub struct SearchResult {
    pub path: String,
    pub line: usize,
    pub score: f64,
    pub snippet: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub snippet_line: Option<usize>,
}

fn tokenize(s: &str) -> Vec<String> {
    let mut out = Vec::new();
    words(s, |word, bigram| {
        out.push(if bigram {
            word.to_owned()
        } else {
            word.to_lowercase()
        });
    });
    out
}

fn words(s: &str, mut visit: impl FnMut(&str, bool)) {
    for part in s.split(|c: char| is_word_separator(c) || c.is_whitespace()) {
        if part.is_empty() {
            continue;
        }
        let mut start = 0;
        for (i, c) in part.char_indices() {
            if c.is_uppercase() && i > start {
                visit(&part[start..i], false);
                start = i;
            }
        }
        visit(&part[start..], false);
    }
    let mut previous = None;
    for (i, c) in s.char_indices() {
        if (c as u32) >= 0x3000 {
            if let Some(start) = previous {
                visit(&s[start..i + c.len_utf8()], true);
            }
            previous = Some(i);
        } else {
            previous = None;
        }
    }
}

fn is_word_separator(c: char) -> bool {
    matches!(
        c,
        '/' | '.' | '-' | '_' | '(' | ')' | '{' | '}' | ';' | ',' | '='
    )
}

#[derive(Clone, Copy)]
enum SourceMode {
    Stock,
    #[cfg(target_os = "linux")]
    Disk,
}

fn files(root: &Path, mode: SourceMode) -> io::Result<Vec<String>> {
    let mut command = Command::new("git");
    #[cfg(target_os = "linux")]
    sqlite_ops::die_with_parent(&mut command);
    let out = command
        .args([
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ])
        .current_dir(root)
        .output()?;
    if !out.status.success() {
        return Err(io::Error::other("git ls-files failed"));
    }
    // Git can exit successfully after skipping an unreadable untracked directory.
    if !matches!(mode, SourceMode::Stock) && !out.stderr.is_empty() {
        return Err(io::Error::other(
            "source_enumeration: git ls-files emitted diagnostics; check repository access",
        ));
    }
    Ok(out
        .stdout
        .split(|&byte| byte == 0)
        .filter(|path| !path.is_empty())
        // SearchResult and path scopes use UTF-8. Skip unrepresentable names individually.
        .filter_map(|path| std::str::from_utf8(path).ok().map(str::to_owned))
        .collect())
}
#[derive(PartialEq, Eq)]
struct Source {
    path: String,
    hash: blake3::Hash,
}

impl Source {
    fn read(&self, root: &Path) -> io::Result<Option<String>> {
        self.read_with(root, SourceMode::Stock)
    }

    fn read_with(&self, root: &Path, mode: SourceMode) -> io::Result<Option<String>> {
        let bytes = read_regular(root, &self.path, None, mode)?.ok_or_else(|| {
            io::Error::other(format!("source is no longer a regular file: {}", self.path))
        })?;
        if blake3::hash(&bytes) != self.hash {
            return Err(io::Error::other(format!(
                "source changed during search: {}",
                self.path
            )));
        }
        Ok(String::from_utf8(bytes).ok())
    }
}

fn source_error(path: &str, err: io::Error) -> io::Error {
    io::Error::new(err.kind(), format!("read source {path}: {err}"))
}

// Git can still list tracked children of a directory replaced by a symlink.
// Check each component from the root, including on rereads of ranked files.
fn read_regular(
    root: &Path,
    relative: &str,
    previous: Option<&Source>,
    _mode: SourceMode,
) -> io::Result<Option<Vec<u8>>> {
    let path = root.join(relative);
    let meta = match fs::symlink_metadata(&path) {
        Ok(meta) => meta,
        // Tracked files deleted in the working tree are still listed.
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) =>
        {
            return Ok(None)
        }
        Err(e) => return Err(source_error(relative, e)),
    };
    if !meta.is_file() {
        return Ok(None);
    }
    #[cfg(target_os = "linux")]
    if matches!(_mode, SourceMode::Disk) {
        return sqlite_ops::read_source(relative, &meta)
            .map(Some)
            .map_err(|e| source_error(relative, e));
    }
    // Sorted siblings share the parent check only during this snapshot.
    fn parent(path: &str) -> Option<&str> {
        path.rsplit_once('/').map(|(dir, _)| dir)
    }
    if previous.is_none_or(|source| parent(&source.path) != parent(relative)) {
        for (end, _) in relative.match_indices('/') {
            let meta = fs::symlink_metadata(root.join(&relative[..end]))
                .map_err(|e| source_error(relative, e))?;
            if !meta.is_dir() {
                return Err(io::Error::other(format!(
                    "invalid source directory: {relative}"
                )));
            }
        }
    }
    fs::read(path)
        .map(Some)
        .map_err(|e| source_error(relative, e))
}

fn snapshot(root: &Path) -> io::Result<Vec<Source>> {
    snapshot_with(root, SourceMode::Stock)
}

fn snapshot_with(root: &Path, mode: SourceMode) -> io::Result<Vec<Source>> {
    let mut sources = Vec::new();
    let mut paths = files(root, mode)?;
    paths.sort_unstable();
    paths.dedup();
    for relative in paths {
        let Some(bytes) = read_regular(root, &relative, sources.last(), mode)? else {
            continue;
        };
        if !bytes.contains(&0) {
            sources.push(Source {
                path: relative,
                hash: blake3::hash(&bytes),
            });
        }
    }
    Ok(sources)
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
        for line in lines.by_ref().take(CHUNK_LINES) {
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
    end_line: usize,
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

fn snippet<'a>(chunk: &'a str, terms: &HashSet<&str>) -> (&'a str, usize) {
    let Some((prefix_end, _)) = chunk.char_indices().nth(SNIPPET_MAX) else {
        return (chunk, 0);
    };
    let mut seen = HashSet::new();
    let mut best_score = (0, 0);
    let mut best_span = (0, 0);
    for line in chunk.split('\n') {
        seen.clear();
        let mut matches = 0;
        let mut first = usize::MAX;
        let mut last = 0;
        words(line, |word, bigram| {
            let start = word.as_ptr() as usize - chunk.as_ptr() as usize;
            let matched =
                if !bigram && (!word.is_ascii() || word.as_bytes()[0].is_ascii_uppercase()) {
                    terms.get(word.to_lowercase().as_str())
                } else {
                    terms.get(word)
                };
            if let Some(&term) = matched {
                matches += 1;
                if seen.insert(term) {
                    first = first.min(start);
                    last = last.max(start + word.len());
                }
            }
        });
        if (seen.len(), matches) > best_score {
            best_score = (seen.len(), matches);
            best_span = (first, last);
        }
        if best_score.0 == terms.len() && best_span.1 <= prefix_end {
            return (&chunk[..prefix_end], 0);
        }
    }
    let (first, last) = best_span;
    if last <= prefix_end {
        return (&chunk[..prefix_end], 0);
    }

    let start = chunk[..first]
        .char_indices()
        .rev()
        .nth(SNIPPET_MAX / 5 - 1)
        .map_or(0, |(start, _)| start);
    let end = chunk[start..]
        .char_indices()
        .nth(SNIPPET_MAX)
        .map_or(chunk.len(), |(end, _)| start + end);
    let skipped_lines = chunk.as_bytes()[..start]
        .iter()
        .filter(|&&b| b == b'\n')
        .count();
    (&chunk[start..end], skipped_lines)
}

impl Ranking {
    fn new(limit: usize) -> Self {
        Self {
            hits: BinaryHeap::new(),
            limit,
        }
    }

    fn record(&mut self, file: usize, line: usize, end_line: usize, score: f64) {
        if score > 0.0 {
            let hit = Hit {
                file,
                line,
                end_line,
                score,
            };
            if self.hits.len() < self.limit {
                self.hits.push(hit);
            } else if let Some(mut worst) = self.hits.peek_mut() {
                if hit < *worst {
                    *worst = hit;
                }
            }
        }
    }

    fn results(
        self,
        root: &Path,
        sources: &[Source],
        terms: &[String],
        mode: SourceMode,
    ) -> io::Result<Vec<SearchResult>> {
        let hits = self.hits.into_sorted_vec();
        let mut by_source: Vec<_> = (0..hits.len()).collect();
        by_source.sort_unstable_by_key(|&i| (hits[i].file, hits[i].line));
        let mut snippets = vec![(String::new(), None); hits.len()];
        let terms = terms.iter().map(String::as_str).collect();
        for group in by_source.chunk_by(|&a, &b| hits[a].file == hits[b].file) {
            let source = &sources[hits[group[0]].file];
            let text = source
                .read_with(root, mode)?
                .ok_or_else(|| io::Error::other("ranked source is not UTF-8"))?;
            let mut lines = text.lines();
            let mut next_line = 1;
            for &i in group {
                let start = hits[i].line;
                let end = hits[i].end_line;
                let chunk = lines
                    .by_ref()
                    .skip(start - next_line)
                    .take(end - start + 1)
                    .collect::<Vec<_>>()
                    .join("\n");
                let (excerpt, skipped) = snippet(&chunk, &terms);
                snippets[i] = (excerpt.to_owned(), (skipped > 0).then_some(start + skipped));
                next_line = end + 1;
            }
        }
        Ok(hits
            .into_iter()
            .zip(snippets)
            .map(|(hit, (snippet, snippet_line))| SearchResult {
                path: sources[hit.file].path.clone(),
                line: hit.line,
                score: hit.score,
                snippet,
                snippet_line,
            })
            .collect())
    }
}

fn cache_root() -> Option<PathBuf> {
    dirs::cache_dir().map(|d| d.join(CACHE_DIR))
}
pub(crate) fn repository_hash(root: &Path) -> String {
    blake3::hash(root.to_string_lossy().as_bytes())
        .to_hex()
        .to_string()
}
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Deserialize, serde::Serialize)]
pub enum IndexState {
    Reused,
    Rebuilt,
}

#[derive(serde::Deserialize, serde::Serialize)]
pub struct SearchOutcome {
    pub results: Vec<SearchResult>,
    pub index: IndexState,
}

#[derive(serde::Serialize)]
pub struct UsageRecord {
    pub repo: String,
    pub duration_ms: u128,
    pub top_k: usize,
    pub results: usize,
    pub index: &'static str,
}

pub fn append_usage(record: &UsageRecord) {
    let Some(root) = cache_root() else {
        eprintln!("code-bm25-mcp: usage log unavailable");
        return;
    };
    let result = (|| -> io::Result<()> {
        fs::create_dir_all(&root)?;
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(root.join("usage.ndjson"))?;
        let mut line = serde_json::to_vec(record).map_err(io::Error::other)?;
        line.push(b'\n');
        file.write_all(&line)?;
        Ok(())
    })();
    if result.is_err() {
        eprintln!("code-bm25-mcp: usage log unavailable");
    }
}

pub struct Search {
    root: PathBuf,
    index: Option<compact::Index>,
}

impl Search {
    pub fn new(root: PathBuf) -> Self {
        Self { root, index: None }
    }

    pub fn search(
        &mut self,
        query: &str,
        top_k: usize,
        scope: Option<&str>,
    ) -> io::Result<SearchOutcome> {
        let result = self.search_snapshot(query, top_k, scope);
        if result.is_err() {
            self.index = None;
        }
        result
    }

    fn search_snapshot(
        &mut self,
        query: &str,
        top_k: usize,
        scope: Option<&str>,
    ) -> io::Result<SearchOutcome> {
        let sources = snapshot(&self.root)?;
        let (index, state) = match &mut self.index {
            Some(index) if index.sources == sources => {
                drop(sources);
                (index, IndexState::Reused)
            }
            slot => {
                // Release the old generation before allocating its replacement.
                *slot = None;
                let replacement = compact::Index::build(&self.root, sources)?;
                (slot.insert(replacement), IndexState::Rebuilt)
            }
        };
        let results = index.search(&self.root, &tokenize(query), top_k, &Scope::new(scope))?;
        Ok(SearchOutcome {
            results,
            index: state,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    struct Repo(PathBuf);

    impl Repo {
        fn new(name: &str) -> Self {
            let path =
                std::env::temp_dir().join(format!("code-bm25-mcp-{}-{name}", std::process::id()));
            fs::create_dir(&path).unwrap();
            let repo = Self(path);
            repo.git(&["init", "-q", "--template="]);
            repo
        }

        fn git(&self, args: &[&str]) {
            assert!(Command::new("git")
                .args(args)
                .current_dir(&self.0)
                .status()
                .unwrap()
                .success());
        }
    }

    impl Drop for Repo {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    #[test]
    fn tokenizer_covers_required_forms() {
        let t = tokenize("src/myThing_name-日本語");
        assert!(
            t.contains(&"my".into())
                && t.contains(&"thing".into())
                && t.contains(&"name".into())
                && t.iter().any(|x| x.chars().count() == 2)
        );
    }

    #[test]
    fn finds_identifier_bounded_by_call_punctuation() {
        let repo = Repo::new("punctuation");
        fs::write(repo.0.join("call.rs"), "response();\n").unwrap();
        fs::write(repo.0.join("other.rs"), "myresponse();\n").unwrap();
        let mut search = Search::new(repo.0.clone());
        for query in ["response", "response();"] {
            let results = search.search(query, 8, None).unwrap().results;
            assert_eq!(results.len(), 1);
            assert_eq!(results[0].path, "call.rs");
            assert_eq!(results[0].snippet, "response();");
        }
    }

    #[cfg(unix)]
    #[test]
    fn finds_git_paths_with_unicode_and_literal_special_characters() {
        let repo = Repo::new("git-paths");
        repo.git(&["config", "core.quotePath", "true"]);
        let names = [
            "日本語.md",
            "space and\ttab.txt",
            "line\nfeed.txt",
            "quote\"\\name.txt",
            "quote\"/name.txt",
        ];
        fs::create_dir(repo.0.join("quote\"")).unwrap();
        for name in names {
            fs::write(repo.0.join(name), "filenamefixture\n").unwrap();
        }
        repo.git(&["add", "--", names[0], names[2], names[3]]);
        let mut search = Search::new(repo.0.clone());
        let outcome = search.search("filenamefixture", 8, None).unwrap();
        assert_eq!(outcome.results.len(), names.len());
        for name in names {
            let results = search
                .search("filenamefixture", 8, Some(name))
                .unwrap()
                .results;
            assert_eq!(results.len(), 1);
            assert_eq!(results[0].path, name);
        }
        repo.git(&["mv", "--", names[0], "日本語\n改名.md"]);
        let outcome = search.search("filenamefixture", 8, None).unwrap();
        assert_eq!(outcome.index, IndexState::Rebuilt);
        assert_eq!(outcome.results.len(), names.len());
        assert!(!outcome.results.iter().any(|hit| hit.path == names[0]));
        assert!(outcome
            .results
            .iter()
            .any(|hit| hit.path == "日本語\n改名.md"));
    }

    #[test]
    fn snippet_preserves_a_late_match_and_its_line() {
        let repo = Repo::new("snippet");
        let text = format!("{}\n{} response();\n", "表".repeat(720), "界".repeat(720));
        fs::write(repo.0.join("large.rs"), text).unwrap();
        let mut search = Search::new(repo.0.clone());
        let result = search
            .search("response", 1, None)
            .unwrap()
            .results
            .remove(0);
        assert_eq!(result.line, 1);
        assert_eq!(result.snippet_line, Some(2));
        assert!(result.snippet.contains("response();"));
        assert!(result.snippet.chars().count() <= SNIPPET_MAX);
        assert_eq!(
            snippet("response();", &HashSet::from(["response"])),
            ("response();", 0)
        );
    }

    #[test]
    fn usage_record_has_only_safe_fields() {
        let record = UsageRecord {
            repo: "repo-hash".into(),
            duration_ms: 12,
            top_k: 8,
            results: 0,
            index: "reused",
        };
        let json = serde_json::to_string(&record).unwrap();
        assert_eq!(json.lines().count(), 1);
        let value: serde_json::Value = serde_json::from_str(&json).unwrap();
        let keys = value
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .collect::<BTreeSet<_>>();
        assert_eq!(
            keys,
            ["duration_ms", "index", "repo", "results", "top_k"]
                .into_iter()
                .map(String::from)
                .collect()
        );
        assert!(!json.contains("query"));
        assert!(!json.contains("path"));
        assert!(!json.contains("snippet"));
        assert!(!json.contains("/repository/root"));
    }

    #[test]
    fn search_reports_rebuild_then_reuse_and_result_count() {
        let repo = Repo::new("reuse");
        let root = &repo.0;
        fs::write(root.join("sample.rs"), "fn target_symbol() {}\n").unwrap();
        repo.git(&["add", "sample.rs"]);

        let mut search = Search::new(root.clone());
        let first = search.search("target_symbol", 8, None).unwrap();
        assert_eq!(first.index, IndexState::Rebuilt);
        assert_eq!(first.results.len(), 1);
        let second = search.search("target_symbol", 8, None).unwrap();
        assert_eq!(second.index, IndexState::Reused);
        assert_eq!(second.results.len(), 1);

        fs::write(root.join("sample.rs"), "fn changed_symbol() {}\n").unwrap();
        let changed = search.search("changed_symbol", 8, None).unwrap();
        assert_eq!(changed.index, IndexState::Rebuilt);
        assert_eq!(changed.results.len(), 1);
    }

    #[test]
    fn source_change_is_rejected_during_build_and_snippet_read() {
        let repo = Repo::new("change");
        let path = repo.0.join("sample.rs");
        fs::write(&path, "original\n").unwrap();
        let sources = snapshot(&repo.0).unwrap();
        let index = compact::Index::build(&repo.0, snapshot(&repo.0).unwrap()).unwrap();
        fs::write(&path, "modified\n").unwrap();
        let error = compact::Index::build(&repo.0, sources).err().unwrap();
        assert!(error.to_string().contains("source changed"));
        let error = index
            .search(&repo.0, &tokenize("original"), 1, &Scope::new(None))
            .unwrap_err();
        assert!(error.to_string().contains("source changed"));
    }

    #[cfg(unix)]
    #[test]
    fn tracked_file_below_replaced_parent_is_not_read() {
        let repo = Repo::new("parent-link");
        let outside = Repo::new("outside");
        for root in [&repo.0, &outside.0] {
            fs::create_dir_all(root.join("dir/sub")).unwrap();
            fs::write(root.join("dir/sub/file"), "original").unwrap();
        }
        repo.git(&["add", "dir/sub/file"]);
        let sources = snapshot(&repo.0).unwrap();
        fs::remove_dir_all(repo.0.join("dir")).unwrap();
        std::os::unix::fs::symlink(outside.0.join("dir"), repo.0.join("dir")).unwrap();
        assert!(snapshot(&repo.0).is_err());
        assert!(sources[0].read(&repo.0).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn snapshot_io_error_invalidates_resident_index_and_retry_rebuilds() {
        let repo = Repo::new("recovery");
        let dir = repo.0.join("dir");
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("sample.rs"), "original\n").unwrap();
        repo.git(&["add", "dir/sample.rs"]);
        let mut search = Search::new(repo.0.clone());
        assert_eq!(search.search("original", 8, None).unwrap().results.len(), 1);

        fs::rename(&dir, repo.0.join("saved")).unwrap();
        std::os::unix::fs::symlink("dir", &dir).unwrap();
        let error = search.search("original", 8, None).err().unwrap();
        assert!(error.to_string().contains("dir/sample.rs"));
        assert!(search.index.is_none());

        fs::remove_file(&dir).unwrap();
        fs::rename(repo.0.join("saved"), &dir).unwrap();
        let found = search.search("original", 8, None).unwrap();
        assert_eq!(found.index, IndexState::Rebuilt);
        assert_eq!(found.results.len(), 1);
    }
}
