impl Index {
    pub(super) fn report_memory(&self) {
        use std::mem::size_of;

        fn vector<T>(items: &Vec<T>) -> (usize, usize) {
            (
                items.len() * size_of::<T>(),
                items.capacity() * size_of::<T>(),
            )
        }

        fn buffers<T>(items: impl Iterator<Item = (usize, usize)>) -> (usize, usize) {
            items.fold((0, 0), |(len, capacity), (used, reserved)| {
                (
                    len + used * size_of::<T>(),
                    capacity + reserved * size_of::<T>(),
                )
            })
        }

        let rows = [
            ("sources", vector(&self.sources)),
            (
                "source_paths",
                buffers::<u8>(
                    self.sources
                        .iter()
                        .map(|s| (s.path.len(), s.path.capacity())),
                ),
            ),
            ("files", vector(&self.files)),
            (
                "path_counts",
                buffers::<Count>(
                    self.files
                        .iter()
                        .map(|f| (f.path_counts.len(), f.path_counts.capacity())),
                ),
            ),
            ("documents", vector(&self.documents)),
            ("body_counts", vector(&self.counts)),
            (
                "terms",
                (
                    self.dictionary.words.text.len(),
                    self.dictionary.words.text.capacity(),
                ),
            ),
            ("term_offsets", vector(&self.dictionary.words.starts)),
            ("sorted_ids", vector(&self.dictionary.sorted_ids)),
            (
                "document_frequency",
                vector(&self.dictionary.document_frequency),
            ),
        ];
        for (name, (len, capacity)) in rows {
            eprintln!("phase41-index {name} {len} {capacity}");
        }
        eprintln!(
            "phase41-shape {} {} {} {} {} {} {} {}",
            self.sources.len(),
            self.documents.len(),
            self.counts.len(),
            self.dictionary.words.starts.len(),
            0,
            0,
            size_of::<Document>(),
            size_of::<Self>(),
        );
        eprintln!("phase41-token-occurrences {}", self.corpus.total_length);
    }
}
