//! Measurement-only instrumentation for an exported Phase 6 source tree.
use std::{
    alloc::{GlobalAlloc, Layout, System},
    cell::RefCell,
    ffi::c_int,
    sync::atomic::{AtomicUsize, Ordering::Relaxed},
    time::Instant,
};

const HEAP: bool = option_env!("BM25_PHASE72_HEAP").is_some();

pub const fn heap_enabled() -> bool {
    HEAP
}
static LIVE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);
static GROW: AtomicUsize = AtomicUsize::new(0);
static FREE: AtomicUsize = AtomicUsize::new(0);

fn change(before: usize, after: usize) {
    if !HEAP {
        return;
    }
    if after >= before {
        let n = after - before;
        let live = LIVE.fetch_add(n, Relaxed) + n;
        PEAK.fetch_max(live, Relaxed);
        GROW.fetch_add(n, Relaxed);
    } else {
        let n = before - after;
        LIVE.fetch_sub(n, Relaxed);
        FREE.fetch_add(n, Relaxed);
    }
}

struct Allocator;

unsafe impl GlobalAlloc for Allocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let ptr = System.alloc(layout);
        if !ptr.is_null() {
            change(0, layout.size());
        }
        ptr
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let ptr = System.alloc_zeroed(layout);
        if !ptr.is_null() {
            change(0, layout.size());
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        change(layout.size(), 0);
        System.dealloc(ptr, layout);
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        let new = System.realloc(ptr, layout, size);
        if !new.is_null() {
            change(layout.size(), size);
        }
        new
    }
}

#[global_allocator]
static ALLOCATOR: Allocator = Allocator;

#[repr(usize)]
#[derive(Clone, Copy)]
pub enum Stage {
    Git,
    SnapshotRead,
    BuildRead,
    Chunk,
    Tokenize,
    Index,
    Stats,
    Score,
    DisplayRead,
    Snippet,
    Release,
}

const NAMES: [&str; 11] = [
    "git", "snapshot_read_hash", "build_read_hash", "chunk", "tokenize", "index", "stats",
    "score_rank", "display_read_hash", "snippet", "release_index",
];

#[derive(Clone, Copy)]
struct Row {
    calls: u64,
    ns: u128,
    peak: usize,
    growth: usize,
    transient: usize,
    grow: usize,
    free: usize,
}

const EMPTY: Row = Row { calls: 0, ns: 0, peak: 0, growth: 0, transient: 0, grow: 0, free: 0 };
thread_local! {
    static ROWS: RefCell<[Row; NAMES.len()]> = const { RefCell::new([EMPTY; NAMES.len()]) };
}

pub struct Span {
    stage: Stage,
    time: Instant,
    live: usize,
    grow: usize,
    free: usize,
}

// Spans on the search thread never nest. Heap counters also see other Rust threads.
pub fn start(stage: Stage) -> Span {
    let live = LIVE.load(Relaxed);
    if HEAP {
        PEAK.store(live, Relaxed);
    }
    Span {
        stage,
        live,
        grow: GROW.load(Relaxed),
        free: FREE.load(Relaxed),
        time: Instant::now(),
    }
}

impl Drop for Span {
    fn drop(&mut self) {
        let ns = self.time.elapsed().as_nanos();
        ROWS.with(|rows| {
            let mut rows = rows.borrow_mut();
            let row = &mut rows[self.stage as usize];
            row.calls += 1;
            row.ns += ns;
            if HEAP {
                let peak = PEAK.load(Relaxed);
                row.peak = row.peak.max(peak);
                row.growth = row.growth.max(peak.saturating_sub(self.live));
                row.transient =
                    row.transient.max(peak.saturating_sub(self.live.max(LIVE.load(Relaxed))));
                row.grow += GROW.load(Relaxed) - self.grow;
                row.free += FREE.load(Relaxed) - self.free;
            }
        });
    }
}

pub fn measure<T>(stage: Stage, work: impl FnOnce() -> T) -> T {
    let _span = start(stage);
    work()
}

#[repr(C)]
struct MallInfo {
    arena: usize,
    ordblks: usize,
    smblks: usize,
    hblks: usize,
    hblkhd: usize,
    usmblks: usize,
    fsmblks: usize,
    uordblks: usize,
    fordblks: usize,
    keepcost: usize,
}

extern "C" {
    fn mallinfo2() -> MallInfo;
    fn malloc_trim(pad: usize) -> c_int;
}

pub fn mark(label: &str) {
    if HEAP {
        let info = unsafe { mallinfo2() };
        eprintln!(
            "phase72-heap {label} {} {} {} {} {}",
            LIVE.load(Relaxed), info.arena, info.uordblks, info.fordblks, info.hblkhd,
        );
    }
}

pub fn finish() {
    ROWS.with(|rows| {
        for (name, row) in NAMES.iter().zip(rows.replace([EMPTY; NAMES.len()])) {
            eprintln!(
                "phase72-stage {name} {} {} {} {} {} {} {}",
                row.calls, row.ns, row.peak, row.growth, row.transient, row.grow, row.free,
            );
        }
    });
    mark("request_end");
    eprintln!("phase72-end");
}

pub fn trim() {
    if HEAP {
        let result = unsafe { malloc_trim(0) };
        eprintln!("phase72-trim {result}");
    }
}

pub fn release_requested() -> bool {
    static REQUESTS: AtomicUsize = AtomicUsize::new(0);
    HEAP && std::env::var("BM25_PHASE72_RELEASE_REQUEST")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .is_some_and(|target| REQUESTS.fetch_add(1, Relaxed) + 1 == target)
}

pub fn resident(label: &str) {
    if let Ok(text) = std::fs::read_to_string("/proc/self/smaps_rollup") {
        for line in text.lines() {
            let mut parts = line.split_whitespace();
            match parts.next() {
                Some(key @ ("Rss:" | "Pss:" | "Pss_Anon:" | "Pss_File:" | "Anonymous:")) => {
                    if let Some(value) = parts.next() {
                        eprintln!("phase72-resident {label} {key} {value}");
                    }
                }
                _ => {}
            }
        }
    }
}
