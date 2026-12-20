//! Instrumentation compiled only into the disposable Phase 1 benchmark binary.
use std::{
    alloc::{GlobalAlloc, Layout, System},
    cell::RefCell,
    ffi::{c_int, c_long},
    sync::atomic::{AtomicUsize, Ordering::Relaxed},
    time::Instant,
};

struct TrackedAllocator;

#[global_allocator]
static ALLOCATOR: TrackedAllocator = TrackedAllocator;
static LIVE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);
static ALLOCATED: AtomicUsize = AtomicUsize::new(0);

fn grow(bytes: usize) {
    let live = LIVE.fetch_add(bytes, Relaxed) + bytes;
    PEAK.fetch_max(live, Relaxed);
    ALLOCATED.fetch_add(bytes, Relaxed);
}

// System handles the layouts and pointers. Update the counters only on success.
unsafe impl GlobalAlloc for TrackedAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc(layout) };
        if !ptr.is_null() {
            grow(layout.size());
        }
        ptr
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc_zeroed(layout) };
        if !ptr.is_null() {
            grow(layout.size());
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        LIVE.fetch_sub(layout.size(), Relaxed);
        unsafe { System.dealloc(ptr, layout) };
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        let ptr = unsafe { System.realloc(ptr, layout, size) };
        if !ptr.is_null() {
            if size >= layout.size() {
                grow(size - layout.size());
            } else {
                LIVE.fetch_sub(layout.size() - size, Relaxed);
            }
        }
        ptr
    }
}

#[repr(C)]
struct Timespec {
    sec: c_long,
    nsec: c_long,
}

unsafe extern "C" {
    fn clock_gettime(id: c_int, ts: *mut Timespec) -> c_int;
}

fn thread_cpu_ns() -> u64 {
    // CLOCK_THREAD_CPUTIME_ID on 64-bit Linux.
    let mut ts = Timespec { sec: 0, nsec: 0 };
    assert_eq!(unsafe { clock_gettime(3, &mut ts) }, 0);
    ts.sec as u64 * 1_000_000_000 + ts.nsec as u64
}

#[derive(Clone, Copy, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    Enumerate,
    ReadHash,
    ManifestSort,
    IndexLoad,
    ReadSource,
    Chunk,
    Tokenize,
    IndexDocuments,
    IndexStats,
    IndexSave,
    QueryTokenize,
    Score,
    Extract,
    SortTopK,
}

const STAGES: [Stage; 14] = [
    Stage::Enumerate,
    Stage::ReadHash,
    Stage::ManifestSort,
    Stage::IndexLoad,
    Stage::ReadSource,
    Stage::Chunk,
    Stage::Tokenize,
    Stage::IndexDocuments,
    Stage::IndexStats,
    Stage::IndexSave,
    Stage::QueryTokenize,
    Stage::Score,
    Stage::Extract,
    Stage::SortTopK,
];

#[derive(Clone, Copy, Default, serde::Serialize)]
struct Metrics {
    calls: u64,
    wall_ns: u128,
    cpu_ns: u64,
    heap_peak_bytes: usize,
    heap_peak_increase_bytes: usize,
    heap_allocated_bytes: usize,
    logical_read_bytes: usize,
    logical_write_bytes: usize,
}

#[derive(Default, serde::Serialize)]
struct Corpus {
    files: usize,
    documents: usize,
    vocabulary: usize,
    matches: usize,
}

thread_local! {
    static METRICS: RefCell<[Metrics; STAGES.len()]> = RefCell::new([Metrics::default(); STAGES.len()]);
    static CORPUS: RefCell<Corpus> = RefCell::new(Corpus::default());
}

// Only the synchronous search thread calls this. Stages must not be nested.
pub fn measure<T>(stage: Stage, operation: impl FnOnce() -> T) -> T {
    let live = LIVE.load(Relaxed);
    let allocated = ALLOCATED.load(Relaxed);
    PEAK.store(live, Relaxed);
    let cpu = thread_cpu_ns();
    let wall = Instant::now();
    let result = operation();
    let wall = wall.elapsed().as_nanos();
    let cpu = thread_cpu_ns() - cpu;
    let peak = PEAK.load(Relaxed);
    let allocated = ALLOCATED.load(Relaxed) - allocated;
    METRICS.with_borrow_mut(|all| {
        let m = &mut all[stage as usize];
        m.calls += 1;
        m.wall_ns += wall;
        m.cpu_ns += cpu;
        m.heap_peak_bytes = m.heap_peak_bytes.max(peak);
        m.heap_peak_increase_bytes = m.heap_peak_increase_bytes.max(peak.saturating_sub(live));
        m.heap_allocated_bytes += allocated;
    });
    result
}

pub fn logical_io(stage: Stage, read: usize, write: usize) {
    METRICS.with_borrow_mut(|all| {
        all[stage as usize].logical_read_bytes += read;
        all[stage as usize].logical_write_bytes += write;
    });
}

pub fn corpus(files: usize, documents: usize, vocabulary: usize) {
    CORPUS.with_borrow_mut(|c| {
        *c = Corpus {
            files,
            documents,
            vocabulary,
            matches: 0,
        }
    });
}

pub fn matches(count: usize) {
    CORPUS.with_borrow_mut(|c| c.matches = count);
}

pub fn profile<T>(operation: impl FnOnce() -> T) -> T {
    METRICS.with_borrow_mut(|all| all.fill(Metrics::default()));
    CORPUS.with_borrow_mut(|c| *c = Corpus::default());
    let result = operation();
    #[derive(serde::Serialize)]
    struct Profile<'a> {
        corpus: &'a Corpus,
        stages: Vec<(Stage, Metrics)>,
    }
    let stages = METRICS.with_borrow(|all| {
        STAGES
            .into_iter()
            .zip(all.iter().copied())
            .filter(|(_, m)| m.calls > 0)
            .collect()
    });
    CORPUS.with_borrow(|corpus| {
        let json = serde_json::to_string(&Profile { corpus, stages }).unwrap();
        eprintln!("phase1 {json}");
    });
    result
}
