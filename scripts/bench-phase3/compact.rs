use super::*;
use std::ops::Range;

struct Count {
    term: u32,
    count: u32,
}

fn count_for(counts: &[Count], term: u32) -> usize {
    match counts.binary_search_by_key(&term, |entry| entry.term) {
        Ok(i) => counts[i].count as usize,
        Err(_) => 0,
    }
}

#[derive(Default)]
struct Dictionary {
    ids: HashMap<String, u32>,
    document_frequency: Vec<usize>,
}

impl Dictionary {
    fn counts(&mut self, tokens: Vec<String>, output: &mut Vec<Count>) -> io::Result<()> {
        let mut ids = Vec::with_capacity(tokens.len());
        for word in tokens {
            let id = if let Some(&id) = self.ids.get(&word) {
                id
            } else {
                let id = u32::try_from(self.document_frequency.len()).map_err(io::Error::other)?;
                self.ids.insert(word, id);
                self.document_frequency.push(0);
                id
            };
            ids.push(id);
        }
        ids.sort_unstable();
        for group in ids.chunk_by(|a, b| a == b) {
            output.push(Count {
                term: group[0],
                count: u32::try_from(group.len()).map_err(io::Error::other)?,
            });
        }
        Ok(())
    }

    fn record_document(&mut self, body: &[Count], path: &[Count]) {
        for entry in path {
            self.document_frequency[entry.term as usize] += 1;
        }
        for entry in body {
            if count_for(path, entry.term) == 0 {
                self.document_frequency[entry.term as usize] += 1;
            }
        }
    }
}

struct File {
    path_counts: Vec<Count>,
    documents: Range<usize>,
}

struct Document {
    body_counts: Range<usize>,
    length: usize,
    line: usize,
    end_line: usize,
}

pub(super) struct Index {
    pub(super) sources: Vec<Source>,
    files: Vec<File>,
    documents: Vec<Document>,
    counts: Vec<Count>,
    dictionary: Dictionary,
    corpus: CorpusStats,
}

impl Index {
    pub(super) fn build(root: &Path, sources: Vec<Source>) -> io::Result<Self> {
        let mut files = Vec::with_capacity(sources.len());
        let mut documents = Vec::new();
        let mut counts = Vec::new();
        let mut dictionary = Dictionary::default();
        let mut corpus = CorpusStats::new();
        for source in &sources {
            let start = documents.len();
            let mut path_counts = Vec::new();
            if let Some(text) = source.read(root)? {
                if !text.is_empty() {
                    let path_tokens = tokens(&source.path);
                    let path_length = path_tokens.len();
                    dictionary.counts(path_tokens, &mut path_counts)?;
                    chunks(&text, |line, end_line, chunk| {
                        let body_tokens = tokens(chunk);
                        let length = path_length + body_tokens.len();
                        let start = counts.len();
                        dictionary.counts(body_tokens, &mut counts)?;
                        let body_counts = start..counts.len();
                        dictionary.record_document(&counts[body_counts.clone()], &path_counts);
                        corpus.record(length);
                        documents.push(Document {
                            body_counts,
                            length,
                            line,
                            end_line,
                        });
                        Ok(())
                    })?;
                }
            }
            files.push(File {
                path_counts,
                documents: start..documents.len(),
            });
        }
        Ok(Self {
            sources,
            files,
            documents,
            counts,
            dictionary,
            corpus,
        })
    }

    pub(super) fn search(
        &self,
        root: &Path,
        terms: &[String],
        limit: usize,
        scope: &Scope<'_>,
    ) -> io::Result<Vec<SearchResult>> {
        let average = self.corpus.average();
        let query: Vec<_> = terms
            .iter()
            .filter_map(|word| {
                let &id = self.dictionary.ids.get(word)?;
                Some((
                    id,
                    self.corpus
                        .idf(self.dictionary.document_frequency[id as usize]),
                ))
            })
            .collect();
        let mut ranking = Ranking::new(limit);
        if !query.is_empty() {
            for (i, (file, source)) in self.files.iter().zip(&self.sources).enumerate() {
                if !scope.contains(&source.path) {
                    continue;
                }
                let file_query: Vec<_> = query
                    .iter()
                    .map(|&(term, idf)| (term, idf, count_for(&file.path_counts, term)))
                    .collect();
                for doc in &self.documents[file.documents.clone()] {
                    let body = &self.counts[doc.body_counts.clone()];
                    let mut score = 0.0;
                    for &(term, idf, path_tf) in &file_query {
                        score +=
                            contribution(count_for(body, term), path_tf, idf, doc.length, average);
                    }
                    ranking.record(i, doc.line, score);
                }
            }
        }
        ranking.results(root, &self.sources)
    }

    pub(super) fn stats(&self) -> serde_json::Value {
        let mut words = vec![""; self.dictionary.ids.len()];
        for (word, &id) in &self.dictionary.ids {
            words[id as usize] = word;
        }
        let expand = |counts: &[Count]| {
            counts
                .iter()
                .map(|entry| (words[entry.term as usize].to_owned(), entry.count as usize))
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
        let frequencies = words
            .into_iter()
            .map(str::to_owned)
            .zip(self.dictionary.document_frequency.iter().copied())
            .collect();
        report_stats(&self.sources, &self.corpus, frequencies, documents)
    }
}
