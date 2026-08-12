use blake3::Hasher;
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    process::Command,
};

const CHUNK_LINES: usize = 20;
const SNIPPET_MAX: usize = 600;
const CACHE_DIR: &str = "code-bm25-mcp";

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct SearchResult {
    pub path: String,
    pub line: usize,
    pub score: f64,
    pub snippet: String,
}

#[derive(Clone, PartialEq, serde::Serialize, serde::Deserialize)]
struct ManifestEntry {
    path: String,
    hash: String,
}
#[derive(Clone, serde::Serialize, serde::Deserialize)]
struct Document {
    path: String,
    line: usize,
    text: String,
    body: Vec<String>,
    path_tokens: Vec<String>,
}
#[derive(serde::Serialize, serde::Deserialize)]
struct Index {
    manifest: Vec<ManifestEntry>,
    docs: Vec<Document>,
    df: HashMap<String, usize>,
    avg_len: f64,
}

fn tokenize(s: &str) -> Vec<String> {
    let mut out = Vec::new();
    for part in s.split(|c: char| c == '/' || c == '.' || c == '-' || c == '_' || c.is_whitespace())
    {
        if part.is_empty() {
            continue;
        }
        let mut start = 0;
        for (i, c) in part.char_indices() {
            if c.is_uppercase() && i > start {
                out.push(part[start..i].to_lowercase());
                start = i;
            }
        }
        out.push(part[start..].to_lowercase());
    }
    let mut japanese = String::new();
    for c in s.chars() {
        if (c as u32) >= 0x3000 {
            japanese.push(c);
        } else {
            japanese.clear();
        }
        let n = japanese.chars().count();
        if n >= 2 {
            let v: Vec<_> = japanese.chars().collect();
            out.push(v[n - 2..].iter().collect());
        }
    }
    out
}

fn files(root: &Path) -> io::Result<Vec<PathBuf>> {
    let out = Command::new("git")
        .args(["ls-files", "--cached", "--others", "--exclude-standard"])
        .current_dir(root)
        .output()?;
    if !out.status.success() {
        return Err(io::Error::other("git ls-files failed"));
    }
    Ok(String::from_utf8_lossy(&out.stdout)
        .lines()
        .map(|p| root.join(p))
        .collect())
}
fn manifest(root: &Path) -> io::Result<Vec<ManifestEntry>> {
    let mut m = Vec::new();
    for p in files(root)? {
        let rel = p
            .strip_prefix(root)
            .unwrap()
            .to_string_lossy()
            .replace('\\', "/");
        let md = match fs::symlink_metadata(&p) {
            Ok(x) => x,
            Err(_) => continue,
        };
        if !md.file_type().is_file() {
            continue;
        }
        let bytes = match fs::read(&p) {
            Ok(x) => x,
            Err(_) => continue,
        };
        if bytes.contains(&0) {
            continue;
        }
        m.push(ManifestEntry {
            path: rel,
            hash: blake3::hash(&bytes).to_hex().to_string(),
        });
    }
    m.sort_by(|a, b| a.path.cmp(&b.path));
    m.dedup_by(|a, b| a.path == b.path);
    Ok(m)
}
fn cache_path(root: &Path) -> Option<PathBuf> {
    cache_root().map(|d| d.join(format!("{}.json", repository_hash(root))))
}
fn cache_root() -> Option<PathBuf> {
    dirs::cache_dir().map(|d| d.join(CACHE_DIR))
}
pub(crate) fn repository_hash(root: &Path) -> String {
    let mut h = Hasher::new();
    h.update(root.to_string_lossy().as_bytes());
    h.finalize().to_hex().to_string()
}
fn build(root: &Path, man: Vec<ManifestEntry>) -> Index {
    let mut docs = Vec::new();
    for e in &man {
        let p = root.join(&e.path);
        let text = match fs::read_to_string(&p) {
            Ok(x) => x,
            Err(_) => continue,
        };
        let lines: Vec<_> = text.lines().collect();
        for (i, chunk) in lines.chunks(CHUNK_LINES).enumerate() {
            let t = chunk.join("\n");
            docs.push(Document {
                path: e.path.clone(),
                line: i * CHUNK_LINES + 1,
                body: tokenize(&t),
                path_tokens: tokenize(&e.path),
                text: t,
            });
        }
    }
    let mut df = HashMap::new();
    for d in &docs {
        for t in d
            .body
            .iter()
            .chain(d.path_tokens.iter())
            .collect::<HashSet<_>>()
        {
            *df.entry(t.clone()).or_insert(0) += 1;
        }
    }
    let avg_len = docs
        .iter()
        .map(|d| d.body.len() + d.path_tokens.len())
        .sum::<usize>() as f64
        / docs.len().max(1) as f64;
    Index {
        manifest: man,
        docs,
        df,
        avg_len,
    }
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum IndexState {
    Reused,
    Rebuilt,
}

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

pub fn search(
    root: &Path,
    query: &str,
    top_k: usize,
    scope: Option<&str>,
) -> io::Result<SearchOutcome> {
    let man = manifest(root)?;
    let cp = cache_path(root).ok_or_else(|| io::Error::other("cache directory unavailable"))?;
    fs::create_dir_all(cp.parent().unwrap())?;
    let (index, index_state) = match fs::read_to_string(&cp)
        .ok()
        .and_then(|s| serde_json::from_str::<Index>(&s).ok())
        .filter(|x| x.manifest == man)
    {
        Some(x) => (x, IndexState::Reused),
        None => {
            let x = build(root, man);
            let _ = fs::write(&cp, serde_json::to_vec(&x).unwrap());
            (x, IndexState::Rebuilt)
        }
    };
    let q = tokenize(query);
    let n = index.docs.len() as f64;
    let mut result = Vec::new();
    for d in index.docs {
        if let Some(s) = scope {
            if !(d.path == s || d.path.starts_with(&(s.to_string() + "/"))) {
                continue;
            }
        }
        let len = (d.body.len() + d.path_tokens.len()) as f64;
        let mut score = 0.0;
        for term in &q {
            let mut tf = d.body.iter().filter(|x| *x == term).count() as f64;
            tf += d.path_tokens.iter().filter(|x| *x == term).count() as f64 * 3.0;
            if tf > 0.0 {
                let df = *index.df.get(term).unwrap_or(&0) as f64;
                let idf = ((n - df + 0.5) / (df + 0.5) + 1.0).ln();
                score += idf * tf * 2.2 / (tf + 1.2 * (1.0 - 0.75 + 0.75 * len / index.avg_len));
            }
        }
        if score > 0.0 {
            let snippet = d.text.chars().take(SNIPPET_MAX).collect();
            result.push(SearchResult {
                path: d.path,
                line: d.line,
                score,
                snippet,
            });
        }
    }
    result.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap());
    result.truncate(top_k);
    Ok(SearchOutcome {
        results: result,
        index: index_state,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;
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
        let root = std::env::temp_dir().join(format!("code-bm25-mcp-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        Command::new("git")
            .args(["init", "-q"])
            .current_dir(&root)
            .status()
            .unwrap();
        fs::write(root.join("sample.rs"), "fn target_symbol() {}\n").unwrap();
        Command::new("git")
            .args(["add", "sample.rs"])
            .current_dir(&root)
            .status()
            .unwrap();

        let first = search(&root, "target_symbol", 8, None).unwrap();
        assert_eq!(first.index, IndexState::Rebuilt);
        assert_eq!(first.results.len(), 1);
        let second = search(&root, "target_symbol", 8, None).unwrap();
        assert_eq!(second.index, IndexState::Reused);
        assert_eq!(second.results.len(), 1);

        fs::write(root.join("sample.rs"), "fn changed_symbol() {}\n").unwrap();
        Command::new("git")
            .args(["add", "sample.rs"])
            .current_dir(&root)
            .status()
            .unwrap();
        let changed = search(&root, "changed_symbol", 8, None).unwrap();
        assert_eq!(changed.index, IndexState::Rebuilt);
        assert_eq!(changed.results.len(), 1);
        let _ = fs::remove_dir_all(root);
    }
}
