//! Built only in the evaluation runner's temporary source tree.
use serde::Deserialize;
use std::{io, path::Path};

#[derive(Deserialize)]
struct Request {
    query: String,
    path: Option<String>,
    stats: bool,
}

#[allow(dead_code)]
mod search {
    include!("../search.rs");

    fn frequencies(tokens: &[String]) -> std::collections::BTreeMap<&str, usize> {
        let mut counts = std::collections::BTreeMap::new();
        for token in tokens {
            *counts.entry(token.as_str()).or_insert(0) += 1;
        }
        counts
    }

    pub fn inspect(root: &Path, request: super::Request) -> io::Result<serde_json::Value> {
        let outcome = search(root, &request.query, usize::MAX, request.path.as_deref())?;
        let mut response = serde_json::json!({
            "query_tokens": tokenize(&request.query),
            "results": outcome.results,
        });
        if request.stats {
            let cache = cache_path(root).ok_or_else(|| io::Error::other("no cache directory"))?;
            let mut index: Index = serde_json::from_reader(fs::File::open(cache)?)?;
            index
                .docs
                .sort_by(|a, b| (&a.path, a.line).cmp(&(&b.path, b.line)));
            let docs: Vec<_> = index
                .docs
                .iter()
                .map(|doc| {
                    serde_json::json!({
                        "path": doc.path,
                        "line": doc.line,
                        "end_line": doc.line + doc.text.split('\n').count() - 1,
                        "length": doc.body.len() + doc.path_tokens.len(),
                        "body_tf": frequencies(&doc.body),
                        "path_tf": frequencies(&doc.path_tokens),
                    })
                })
                .collect();
            response["stats"] = serde_json::json!({
                "manifest": index.manifest.iter().map(|entry| &entry.path).collect::<Vec<_>>(),
                "document_count": docs.len(),
                "document_frequency": index.df,
                "average_length": index.avg_len,
                "documents": docs,
            });
        }
        Ok(response)
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let request = serde_json::from_reader(io::stdin().lock())?;
    let response = search::inspect(&std::env::current_dir()?, request)?;
    serde_json::to_writer(io::stdout().lock(), &response)?;
    Ok(())
}
