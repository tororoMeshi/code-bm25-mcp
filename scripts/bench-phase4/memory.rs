//! Linux/glibc diagnostics for the disposable Phase 4.1 release binary.
use std::{
    alloc::{GlobalAlloc, Layout, System},
    ffi::{c_int, c_void},
    fs::File,
    io::Read,
    sync::atomic::{AtomicUsize, Ordering::Relaxed},
};

struct Meter;
#[global_allocator]
static ALLOCATOR: Meter = Meter;
static LIVE: AtomicUsize = AtomicUsize::new(0);
static USABLE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);
static REQUEST: AtomicUsize = AtomicUsize::new(0);

extern "C" {
    fn malloc_usable_size(ptr: *mut c_void) -> usize;
    fn malloc_info(options: c_int, file: *mut c_void) -> c_int;
    fn malloc_trim(pad: usize) -> c_int;
    fn fflush(file: *mut c_void) -> c_int;
    static mut stderr: *mut c_void;
}

fn grow(bytes: usize) {
    let live = LIVE.fetch_add(bytes, Relaxed) + bytes;
    PEAK.fetch_max(live, Relaxed);
}

// On this target System uses glibc allocation functions. The counters cover
// Rust global allocations, including the size class of each live allocation.
unsafe impl GlobalAlloc for Meter {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc(layout) };
        if !ptr.is_null() {
            grow(layout.size());
            USABLE.fetch_add(unsafe { malloc_usable_size(ptr.cast()) }, Relaxed);
        }
        ptr
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc_zeroed(layout) };
        if !ptr.is_null() {
            grow(layout.size());
            USABLE.fetch_add(unsafe { malloc_usable_size(ptr.cast()) }, Relaxed);
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        LIVE.fetch_sub(layout.size(), Relaxed);
        USABLE.fetch_sub(unsafe { malloc_usable_size(ptr.cast()) }, Relaxed);
        unsafe { System.dealloc(ptr, layout) };
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        let old_usable = unsafe { malloc_usable_size(ptr.cast()) };
        let ptr = unsafe { System.realloc(ptr, layout, size) };
        if !ptr.is_null() {
            if size >= layout.size() {
                grow(size - layout.size());
            } else {
                LIVE.fetch_sub(layout.size() - size, Relaxed);
            }
            USABLE.fetch_sub(old_usable, Relaxed);
            USABLE.fetch_add(unsafe { malloc_usable_size(ptr.cast()) }, Relaxed);
        }
        ptr
    }
}

pub fn begin() {
    REQUEST.fetch_add(1, Relaxed);
    PEAK.store(LIVE.load(Relaxed), Relaxed);
    mark("pre_snapshot");
}

pub fn final_request() -> bool {
    std::env::var("BM25_PHASE41_FINAL_REQUEST")
        .ok()
        .and_then(|value| value.parse().ok())
        == Some(REQUEST.load(Relaxed))
}

pub fn mark(stage: &str) {
    let live = LIVE.load(Relaxed);
    let usable = USABLE.load(Relaxed);
    let peak = PEAK.swap(live, Relaxed);
    // The rollup is sampled at the boundary before asking glibc for XML.
    let mut rollup = [0; 4096];
    let length = File::open("/proc/self/smaps_rollup")
        .unwrap()
        .take(4096)
        .read(&mut rollup)
        .unwrap();
    let rollup = std::str::from_utf8(&rollup[..length]).unwrap();
    let kib = |field: &str| {
        rollup
            .lines()
            .find_map(|line| line.strip_prefix(field))
            .unwrap()
            .split_ascii_whitespace()
            .next()
            .unwrap()
    };
    let request = REQUEST.load(Relaxed);
    eprintln!(
        "phase41 {request} {stage} {live} {usable} {peak} {} {} {} {} {}",
        kib("Rss:"),
        kib("Pss:"),
        kib("Anonymous:"),
        kib("Private_Dirty:"),
        kib("Swap:")
    );
    unsafe {
        let stream = stderr;
        assert_eq!(malloc_info(0, stream), 0);
        assert_eq!(fflush(stream), 0);
    }
}

pub fn trim_after_release() {
    let result = unsafe { malloc_trim(0) };
    eprintln!("phase41-trim {result}");
    mark("final_trim");
}
