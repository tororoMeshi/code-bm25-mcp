// Included in the compact module only in the isolated Phase 2 build.
use std::collections::HashMap;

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

impl Index {
    fn stats(&self) -> serde_json::Value {
        let word = |id| self.dictionary.words.get(id).to_owned();
        let expand = |counts: &[Count]| {
            counts
                .iter()
                .map(|entry| (word(entry.term), entry.count as usize))
                .collect::<Frequencies>()
        };
        let mut documents = Vec::new();
        for (file, source) in self.files.iter().zip(&self.sources) {
            for doc in &self.documents[file.documents.clone()] {
                documents.push(DocumentStats {
                    path: source.path.clone(),
                    line: doc.line,
                    end_line: doc.end_line,
                    length: doc.length,
                    body_tf: expand(&self.counts[doc.body_counts.clone()]),
                    path_tf: expand(&file.path_counts),
                });
            }
        }
        let frequencies = self
            .dictionary
            .document_frequency
            .iter()
            .enumerate()
            .map(|(id, &df)| (word(id as u32), df))
            .collect();
        report_stats(&self.sources, &self.corpus, frequencies, documents)
    }
}

pub(crate) fn inspect(
    root: &Path,
    query: &str,
    scope: Option<&str>,
    stats: bool,
) -> io::Result<serde_json::Value> {
    let terms = tokenize(query);
    let index = Index::build(root, snapshot(root)?)?;
    let results = index.search(root, &terms, usize::MAX, &Scope::new(scope))?;
    let mut response = serde_json::json!({"query_tokens": terms, "results": results});
    if stats {
        response["stats"] = index.stats();
    }
    Ok(response)
}
