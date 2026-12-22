use super::*;

#[allow(dead_code)]
pub(crate) fn inspect(
    backend: &mut Backend,
    root: &Path,
    query: &str,
    scope: Option<&str>,
    stats: bool,
) -> io::Result<serde_json::Value> {
    if !backend.enabled() {
        return compact::inspect(root, query, scope, stats);
    }
    let (outcome, report) = backend.search(root, query, usize::MAX, scope, stats)?;
    let mut response = serde_json::json!({
        "query_tokens": tokenize(query),
        "results": outcome.results,
    });
    if stats {
        response["stats"] = report;
    }
    Ok(response)
}

#[allow(dead_code)]
pub(crate) fn backend() -> Backend {
    Backend::from_env()
}

pub(super) fn report(
    store: &impl Store,
    totals: Totals,
    sources: &[Source],
    enabled: bool,
) -> io::Result<serde_json::Value> {
    if !enabled {
        return Ok(serde_json::Value::Null);
    }
    let dictionary = store.dictionary()?;
    let words: HashMap<_, _> = dictionary.iter().map(|(id, word, _)| (*id, word)).collect();
    let expand = |counts: Counts<'_>| -> io::Result<HashMap<&str, usize>> {
        counts
            .entries()
            .map(|(id, tf)| {
                let word = words.get(&id).ok_or_else(|| invalid("unknown term ID"))?;
                Ok((word.as_str(), tf))
            })
            .collect()
    };
    let mut documents = Vec::new();
    store.visit(sources, &Scope::new(None), |i, bytes| {
        FileView::new(bytes)?.visit(|path, doc| {
            documents.push(serde_json::json!({
                "path": sources[i].path,
                "line": doc.line,
                "end_line": doc.end_line,
                "length": doc.length,
                "body_tf": expand(doc.body)?,
                "path_tf": expand(path)?,
            }));
            Ok(())
        })
    })?;
    let frequencies: HashMap<_, _> = dictionary.iter().map(|(_, word, df)| (word, df)).collect();
    Ok(serde_json::json!({
        "manifest": sources.iter().map(|source| &source.path).collect::<Vec<_>>(),
        "document_count": totals.documents,
        "document_frequency": frequencies,
        "average_length": totals.corpus().average(),
        "documents": documents,
    }))
}
