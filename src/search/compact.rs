use super::*;
use hashbrown::{hash_table::Entry, HashTable};
use std::{
    hash::{BuildHasher, RandomState},
    ops::Range,
};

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
struct Words {
    text: String,
    starts: Vec<usize>,
}

impl Words {
    fn get(&self, id: u32) -> &str {
        let index = id as usize;
        let end = self
            .starts
            .get(index + 1)
            .copied()
            .unwrap_or(self.text.len());
        &self.text[self.starts[index]..end]
    }

    fn push(&mut self, word: &str) {
        self.starts.push(self.text.len());
        self.text.push_str(word);
    }
}

struct Dictionary {
    words: Words,
    sorted_ids: Vec<u32>,
    document_frequency: Vec<usize>,
}

impl Dictionary {
    fn id(&self, word: &str) -> Option<u32> {
        let index = self
            .sorted_ids
            .binary_search_by(|&id| self.words.get(id).cmp(word))
            .ok()?;
        Some(self.sorted_ids[index])
    }
}

#[derive(Default)]
struct DictionaryBuilder {
    words: Words,
    ids: HashTable<u32>,
    hasher: RandomState,
    document_frequency: Vec<usize>,
}

impl DictionaryBuilder {
    fn intern(&mut self, word: &str) -> io::Result<u32> {
        let hash = self.hasher.hash_one(word);
        match self.ids.entry(
            hash,
            |&id| self.words.get(id) == word,
            |&id| self.hasher.hash_one(self.words.get(id)),
        ) {
            Entry::Occupied(entry) => Ok(*entry.get()),
            Entry::Vacant(entry) => {
                let id = u32::try_from(self.words.starts.len()).map_err(io::Error::other)?;
                self.words.push(word);
                self.document_frequency.push(0);
                entry.insert(id);
                Ok(id)
            }
        }
    }

    fn counts(&mut self, tokens: Vec<String>, output: &mut Vec<Count>) -> io::Result<()> {
        let mut ids = Vec::with_capacity(tokens.len());
        for word in tokens {
            ids.push(self.intern(&word)?);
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

    fn finish(self) -> Dictionary {
        let Self {
            mut words,
            ids,
            mut document_frequency,
            ..
        } = self;
        drop(ids);
        words.text.shrink_to_fit();
        words.starts.shrink_to_fit();
        document_frequency.shrink_to_fit();

        // Keep insertion-order IDs so all counts and DF entries stay aligned.
        let mut sorted_ids: Vec<_> = (0..words.starts.len()).map(|id| id as u32).collect();
        sorted_ids.sort_unstable_by(|&left, &right| words.get(left).cmp(words.get(right)));
        Dictionary {
            words,
            sorted_ids,
            document_frequency,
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
    pub(super) fn build(root: &Path, mut sources: Vec<Source>) -> io::Result<Self> {
        let mut files = Vec::with_capacity(sources.len());
        let mut documents = Vec::new();
        let mut counts = Vec::new();
        let mut dictionary = DictionaryBuilder::default();
        let mut corpus = CorpusStats::new();
        for source in &sources {
            let start = documents.len();
            let mut path_counts = Vec::new();
            if let Some(text) = source.read(root)? {
                if !text.is_empty() {
                    let path_tokens = tokenize(&source.path);
                    let path_length = path_tokens.len();
                    dictionary.counts(path_tokens, &mut path_counts)?;
                    chunks(&text, |line, end_line, chunk| {
                        let body_tokens = tokenize(chunk);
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
            path_counts.shrink_to_fit();
            files.push(File {
                path_counts,
                documents: start..documents.len(),
            });
        }
        let dictionary = dictionary.finish();
        counts.shrink_to_fit();
        documents.shrink_to_fit();
        sources.shrink_to_fit();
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
        let mut query: Vec<_> = terms
            .iter()
            .filter_map(|word| {
                let id = self.dictionary.id(word)?;
                Some((
                    id,
                    self.corpus
                        .idf(self.dictionary.document_frequency[id as usize]),
                    0,
                ))
            })
            .collect();
        let mut ranking = Ranking::new(limit);
        if !query.is_empty() {
            for (i, (file, source)) in self.files.iter().zip(&self.sources).enumerate() {
                if !scope.contains(&source.path) {
                    continue;
                }
                for (term, _, path_tf) in &mut query {
                    *path_tf = count_for(&file.path_counts, *term);
                }
                for doc in &self.documents[file.documents.clone()] {
                    let body = &self.counts[doc.body_counts.clone()];
                    let mut score = 0.0;
                    for &(term, idf, path_tf) in &query {
                        score +=
                            contribution(count_for(body, term), path_tf, idf, doc.length, average);
                    }
                    ranking.record(i, doc.line, doc.end_line, score);
                }
            }
        }
        ranking.results(root, &self.sources, terms, SourceMode::Stock)
    }
}
