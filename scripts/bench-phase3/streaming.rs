use super::*;

struct Query<'a> {
    ids: HashMap<&'a str, usize>,
    order: Vec<usize>,
}

impl<'a> Query<'a> {
    fn new(terms: &'a [String]) -> Self {
        let mut ids = HashMap::new();
        let mut order = Vec::with_capacity(terms.len());
        for term in terms {
            let next = ids.len();
            order.push(*ids.entry(term.as_str()).or_insert(next));
        }
        Self { ids, order }
    }

    fn count(&self, tokens: &[String], counts: &mut [usize]) {
        counts.fill(0);
        for token in tokens {
            if let Some(&id) = self.ids.get(token.as_str()) {
                counts[id] += 1;
            }
        }
    }
}

fn frequencies(tokens: &[String]) -> Frequencies {
    let mut counts = Frequencies::new();
    for token in tokens {
        *counts.entry(token.clone()).or_default() += 1;
    }
    counts
}

#[derive(Default)]
struct Diagnostics {
    frequencies: Frequencies,
    documents: Vec<DocumentStats>,
}

impl Diagnostics {
    fn record(&mut self, doc: DocumentStats) {
        for word in doc.body_tf.keys().chain(
            doc.path_tf
                .keys()
                .filter(|word| !doc.body_tf.contains_key(*word)),
        ) {
            *self.frequencies.entry(word.clone()).or_default() += 1;
        }
        self.documents.push(doc);
    }
}

pub(super) fn search(
    root: &Path,
    sources: &[Source],
    terms: &[String],
    limit: usize,
    scope: &Scope<'_>,
    inspect: bool,
) -> io::Result<(Vec<SearchResult>, Option<serde_json::Value>)> {
    let query = Query::new(terms);
    let mut ranking = Ranking::new(limit);
    if !inspect && terms.is_empty() {
        return Ok((Vec::new(), None));
    }
    let mut corpus = CorpusStats::new();
    let mut diagnostics = inspect.then(Diagnostics::default);
    let mut df = vec![0; query.ids.len()];
    let mut body_counts = vec![0; df.len()];
    let mut path_counts = vec![0; df.len()];
    for source in sources {
        let Some(text) = source.read(root)? else {
            continue;
        };
        let path_tokens = tokens(&source.path);
        query.count(&path_tokens, &mut path_counts);
        chunks(&text, |line, end_line, chunk| {
            let body = tokens(chunk);
            let length = body.len() + path_tokens.len();
            corpus.record(length);
            query.count(&body, &mut body_counts);
            for ((count, &body_tf), &path_tf) in df.iter_mut().zip(&body_counts).zip(&path_counts) {
                *count += usize::from(body_tf > 0 || path_tf > 0);
            }
            if let Some(report) = &mut diagnostics {
                report.record(DocumentStats {
                    path: source.path.clone(),
                    line,
                    end_line,
                    length,
                    body_tf: frequencies(&body),
                    path_tf: frequencies(&path_tokens),
                });
            }
            Ok(())
        })?;
    }

    let average = corpus.average();
    let idf: Vec<_> = df.iter().map(|&count| corpus.idf(count)).collect();
    if df.iter().any(|&count| count > 0) {
        for (i, source) in sources.iter().enumerate() {
            if !scope.contains(&source.path) {
                continue;
            }
            let Some(text) = source.read(root)? else {
                continue;
            };
            let path_tokens = tokens(&source.path);
            query.count(&path_tokens, &mut path_counts);
            chunks(&text, |line, _, chunk| {
                let body = tokens(chunk);
                let length = body.len() + path_tokens.len();
                query.count(&body, &mut body_counts);
                let mut score = 0.0;
                for &id in &query.order {
                    score +=
                        contribution(body_counts[id], path_counts[id], idf[id], length, average);
                }
                ranking.record(i, line, score);
                Ok(())
            })?;
        }
    }
    let stats = diagnostics
        .map(|report| report_stats(sources, &corpus, report.frequencies, report.documents));
    Ok((ranking.results(root, sources)?, stats))
}
