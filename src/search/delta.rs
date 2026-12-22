//! File-level delta scoring and SQLite payload encoding from Phase 7.2.4.
use super::*;

#[path = "delta_disk.rs"]
mod disk;

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(super) fn search(
    root: &Path,
    query: &str,
    limit: usize,
    path: Option<&str>,
    index: &sqlite_cache::Index<'_>,
) -> io::Result<SearchOutcome> {
    disk::search(root, &tokenize(query), limit, &Scope::new(path), index)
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
    pack: bool,
) -> io::Result<()> {
    let mut ids = Vec::with_capacity(tokens.len());
    for token in tokens {
        ids.push(intern(token)?);
    }
    ids.sort_unstable();
    let groups = ids.chunk_by(|a, b| a == b);
    let pack = pack
        && ids.last().is_some_and(|&id| id <= 0x00ff_ffff)
        && (ids.len() <= u8::MAX as usize
            || groups.clone().all(|group| group.len() <= u8::MAX as usize));
    let prefix = out.len();
    out.extend_from_slice(&[0; 4]);
    let mut pairs = 0;
    for group in groups {
        if pack {
            let pair = (group[0] << 8) | group.len() as u32;
            out.extend_from_slice(&pair.to_le_bytes());
        } else {
            out.extend_from_slice(&group[0].to_le_bytes());
            push_number(out, group.len())?;
        }
        pairs += 1;
    }
    if pairs >= PACKED_COUNTS {
        return Err(invalid("too many terms"));
    }
    let header = if pack { pairs | PACKED_COUNTS } else { pairs };
    out[prefix..prefix + 4].copy_from_slice(&(header as u32).to_le_bytes());
    Ok(())
}

fn build_file(
    source: &Source,
    root: &Path,
    mut intern: impl FnMut(&str) -> io::Result<u32>,
) -> io::Result<Vec<u8>> {
    let pack = true;
    let mut blob = Vec::new();
    if let Some(text) = source
        .read_with(root, SourceMode::Disk)?
        .filter(|text| !text.is_empty())
    {
        let path = tokenize(&source.path);
        write_counts(&mut blob, &path, &mut intern, pack)?;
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
            write_counts(&mut blob, &body, &mut intern, pack)
        })?;
    } else {
        push_number(&mut blob, 0)?;
    }
    blob.shrink_to_fit();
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

const PACKED_COUNTS: usize = 1 << 31;

#[derive(Clone, Copy)]
enum Counts<'a> {
    Packed(&'a [[u8; 4]]),
    Wide(&'a [[u8; 8]]),
}

impl<'a> Counts<'a> {
    fn read(bytes: &mut &'a [u8]) -> io::Result<Self> {
        let header = number(bytes)?;
        let packed = header & PACKED_COUNTS != 0;
        let n = (header & !PACKED_COUNTS)
            .checked_mul(if packed { 4 } else { 8 })
            .ok_or_else(|| invalid("term count overflow"))?;
        let data = take(bytes, n)?;
        if packed {
            Ok(Self::Packed(data.as_chunks::<4>().0))
        } else {
            Ok(Self::Wide(data.as_chunks::<8>().0))
        }
    }

    fn entries(self) -> impl Iterator<Item = (u32, usize)> + 'a {
        let (packed, wide) = match self {
            Self::Packed(pairs) => (pairs, &[][..]),
            Self::Wide(pairs) => (&[][..], pairs),
        };
        packed
            .iter()
            .map(Self::decode_packed)
            .chain(wide.iter().map(Self::decode))
    }

    fn decode_packed(pair: &[u8; 4]) -> (u32, usize) {
        let pair = u32::from_le_bytes(*pair);
        (pair >> 8, (pair & 0xff) as usize)
    }

    fn decode(pair: &[u8; 8]) -> (u32, usize) {
        (
            u32::from_le_bytes(pair[..4].try_into().unwrap()),
            u32::from_le_bytes(pair[4..].try_into().unwrap()) as usize,
        )
    }

    fn get(self, id: u32) -> usize {
        match self {
            Self::Packed(pairs) => pairs
                .binary_search_by_key(&id, |pair| Self::decode_packed(pair).0)
                .ok()
                .map_or(0, |i| Self::decode_packed(&pairs[i]).1),
            Self::Wide(pairs) => pairs
                .binary_search_by_key(&id, |pair| Self::decode(pair).0)
                .ok()
                .map_or(0, |i| Self::decode(&pairs[i]).1),
        }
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
