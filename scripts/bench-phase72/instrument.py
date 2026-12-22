"""Apply instrumentation only to the fixed revision exported by the runner."""

import shutil
from pathlib import Path


HERE = Path(__file__).resolve().parent


def edit(path, replacements):
    source = path.read_text()
    for old, new in replacements:
        if source.count(old) != 1:
            raise ValueError(f"{path.name}: expected one match for {old!r}")
        source = source.replace(old, new)
    path.write_text(source)


def instrument(source):
    src = source / "src"
    shutil.copyfile(HERE / "trace.rs", src / "phase72.rs")
    edit(src / "main.rs", [("mod search;", "mod phase72;\nmod search;")])
    edit(src / "search.rs", [
        ("mod compact;", "mod compact;\nuse crate::phase72::{self, measure, start, Stage};"),
        ("""    let mut paths = files(root)?;
    paths.sort_unstable();
    paths.dedup();""", """    let paths = measure(Stage::Git, || -> io::Result<_> {
        let mut paths = files(root)?;
        paths.sort_unstable();
        paths.dedup();
        Ok(paths)
    })?;"""),
        ("    for relative in paths {", "    for relative in paths {\n        let _span = start(Stage::SnapshotRead);"),
        ("    while lines.peek().is_some() {", "    while lines.peek().is_some() {\n        let chunk_span = phase72::start(Stage::Chunk);"),
        ("        visit(start, start + count - 1, &chunk)?;", "        drop(chunk_span);\n        visit(start, start + count - 1, &chunk)?;"),
        ("        let hits = self.hits.into_sorted_vec();",
         "        let hits = measure(Stage::Score, || self.hits.into_sorted_vec());\n"
         "        let mut rendering = start(Stage::Snippet);"),
        ("""            let text = source
                .read(root)?""", """            drop(rendering);
            let text = measure(Stage::DisplayRead, || source.read(root))?"""),
        ("""                .ok_or_else(|| io::Error::other("ranked source is not UTF-8"))?;""",
         """                .ok_or_else(|| io::Error::other("ranked source is not UTF-8"))?;
            rendering = start(Stage::Snippet);"""),
        ("""        let result = self.search_snapshot(query, top_k, scope);""",
         """        let result = self.search_snapshot(query, top_k, scope);
        phase72::finish();
        if result.is_ok() && phase72::release_requested() {
            phase72::resident("before_drop");
            self.index = None;
            phase72::mark("after_drop");
            phase72::resident("after_drop");
            phase72::trim();
            phase72::mark("after_trim");
            phase72::resident("after_trim");
        }"""),
        ("                *slot = None;", "                measure(Stage::Release, || *slot = None);"),
        ("                (slot.insert(replacement), IndexState::Rebuilt)",
         """                phase72::mark("built");
                if phase72::heap_enabled() {
                    replacement.report_memory();
                }
                (slot.insert(replacement), IndexState::Rebuilt)"""),
        ("        let results = index.search(&self.root, &tokenize(query), top_k, &Scope::new(scope))?;",
         """        let terms = measure(Stage::Tokenize, || tokenize(query));
        let results = index.search(&self.root, &terms, top_k, &Scope::new(scope))?;"""),
    ])
    compact = src / "search/compact.rs"
    edit(compact, [
        ("""        let mut files = Vec::with_capacity(sources.len());""",
         """        let mut files = measure(Stage::Index, || Vec::with_capacity(sources.len()));"""),
        ("            if let Some(text) = source.read(root)? {",
         "            if let Some(text) = measure(Stage::BuildRead, || source.read(root))? {"),
        ("let path_tokens = tokenize(&source.path);",
         "let path_tokens = measure(Stage::Tokenize, || tokenize(&source.path));"),
        ("dictionary.counts(path_tokens, &mut path_counts)?;",
         "measure(Stage::Index, || dictionary.counts(path_tokens, &mut path_counts))?;"),
        ("let body_tokens = tokenize(chunk);", "let body_tokens = measure(Stage::Tokenize, || tokenize(chunk));"),
        ("dictionary.counts(body_tokens, &mut counts)?;",
         "measure(Stage::Index, || dictionary.counts(body_tokens, &mut counts))?;"),
        ("""                        dictionary.record_document(&counts[body_counts.clone()], &path_counts);
                        corpus.record(length);
                        documents.push(Document {
                            body_counts,
                            length,
                            line,
                            end_line,
                        });""",
         """                        measure(Stage::Stats, || {
                            dictionary.record_document(&counts[body_counts.clone()], &path_counts);
                            corpus.record(length);
                        });
                        measure(Stage::Index, || documents.push(Document {
                            body_counts,
                            length,
                            line,
                            end_line,
                        }));"""),
        ("            path_counts.shrink_to_fit();",
         "            let _span = phase72::start(Stage::Index);\n            path_counts.shrink_to_fit();"),
        ("""        let dictionary = dictionary.finish();
        counts.shrink_to_fit();
        documents.shrink_to_fit();
        sources.shrink_to_fit();""",
         """        let dictionary = measure(Stage::Index, || {
            let dictionary = dictionary.finish();
            counts.shrink_to_fit();
            documents.shrink_to_fit();
            sources.shrink_to_fit();
            dictionary
        });"""),
        ("        let average = self.corpus.average();",
         "        let stats = start(Stage::Stats);\n        let average = self.corpus.average();"),
        ("        let mut ranking = Ranking::new(limit);",
         "        drop(stats);\n        let score = start(Stage::Score);\n        let mut ranking = Ranking::new(limit);"),
        ("        ranking.results(root, &self.sources, terms)",
         "        drop(score);\n        ranking.results(root, &self.sources, terms)"),
    ])
    component_report = (HERE.parent / "bench-phase4/memory-index.rs").read_text()
    with compact.open("a") as output:
        output.write("\n" + component_report)
