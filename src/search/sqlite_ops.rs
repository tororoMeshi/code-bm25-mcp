use super::{delta, repository_hash, sqlite_cache::Cache, SearchOutcome};
use serde::{Deserialize, Serialize};
use std::{
    io::{self, Write},
    os::unix::process::{CommandExt, ExitStatusExt},
    path::Path,
    process::Stdio,
    time::Duration,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const MIB: u64 = 1 << 20;

// The dedicated worker starts in the repository root and never changes cwd.
// Resolve every component in one kernel operation, including on snippet rereads.
pub(super) fn read_source(relative: &str, expected: &std::fs::Metadata) -> io::Result<Vec<u8>> {
    use std::{
        ffi::CString,
        fs::File,
        io::Read,
        os::unix::{fs::MetadataExt, io::FromRawFd},
    };

    let name = CString::new(relative).map_err(io::Error::other)?;
    // SAFETY: open_how is an all-integer kernel ABI struct. Zero unused fields.
    let mut how: libc::open_how = unsafe { std::mem::zeroed() };
    how.flags = (libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NONBLOCK | libc::O_NOCTTY) as u64;
    how.resolve = libc::RESOLVE_BENEATH | libc::RESOLVE_NO_SYMLINKS;
    // SAFETY: both pointers remain valid for the syscall. Take ownership only on success.
    let fd = unsafe {
        libc::syscall(
            libc::SYS_openat2,
            libc::AT_FDCWD,
            name.as_ptr(),
            &how,
            std::mem::size_of_val(&how),
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let mut file = unsafe { File::from_raw_fd(fd as i32) };
    let check = |meta: std::fs::Metadata| {
        if !meta.is_file()
            || meta.dev() != expected.dev()
            || meta.ino() != expected.ino()
            || meta.len() != expected.len()
            || meta.ctime() != expected.ctime()
            || meta.ctime_nsec() != expected.ctime_nsec()
        {
            return Err(io::Error::other("source changed during read"));
        }
        Ok(())
    };
    check(file.metadata()?)?;
    let mut bytes = Vec::new();
    bytes
        .try_reserve_exact(expected.len().try_into().map_err(io::Error::other)?)
        .map_err(io::Error::other)?;
    file.read_to_end(&mut bytes)?;
    check(file.metadata()?)?;
    if bytes.len() as u64 != expected.len() {
        return Err(io::Error::other("source length changed during read"));
    }
    Ok(bytes)
}

pub(crate) struct Limits {
    pub(super) tree: u64,
    pub(super) user: u64,
    pub(super) free: u64,
    pub(crate) wait: Duration,
    pub(crate) timeout: Duration,
}

impl Limits {
    pub(crate) fn read() -> io::Result<Self> {
        let tree = setting("BM25_SQLITE_TREE_MIB", 3072, 12, 1_048_576)?;
        let user = setting("BM25_SQLITE_USER_MIB", 8192, tree, 1_048_576)?;
        let wait = setting("BM25_SQLITE_LOCK_MS", 2000, 0, 60_000)?;
        let timeout = setting("BM25_SQLITE_TIMEOUT_MS", 120_000, 1, 600_000)?;
        Ok(Self {
            tree: tree * MIB,
            user: user * MIB,
            free: setting("BM25_SQLITE_FREE_MIB", 128, 0, 1_048_576)? * MIB,
            wait: Duration::from_millis(wait),
            timeout: Duration::from_millis(timeout),
        })
    }
}

fn setting(name: &str, default: u64, min: u64, max: u64) -> io::Result<u64> {
    match std::env::var(name) {
        Err(std::env::VarError::NotPresent) => Ok(default),
        value => value
            .ok()
            .and_then(|value| value.parse::<u64>().ok())
            .filter(|value| (min..=max).contains(value))
            .ok_or_else(|| io::Error::other(format!("{name} must be between {min} and {max}"))),
    }
}

pub(super) fn fault(code: &'static str, message: &str) -> io::Error {
    io::Error::other(format!("{code}: {message}"))
}

pub(super) fn capacity_error(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::ENOSPC | libc::EDQUOT | libc::EFBIG)
    ) || error.to_string().starts_with("capacity:")
}

fn report(error: io::Error) -> String {
    match error.raw_os_error() {
        Some(libc::ENOSPC | libc::EDQUOT | libc::EFBIG) => {
            format!("capacity: SQLite cache write failed; free space or review the quota ({error})")
        }
        Some(libc::ENOMEM | libc::EMFILE | libc::ENFILE | libc::EAGAIN) => {
            format!("resource_exhausted: search worker ran out of OS resources ({error})")
        }
        _ => error.to_string(),
    }
}

#[derive(Deserialize, Serialize)]
pub(crate) struct Request {
    pub(crate) query: String,
    pub(crate) top_k: usize,
    pub(crate) path: Option<String>,
}

type Reply = Result<SearchOutcome, String>;

pub(crate) fn worker() -> io::Result<()> {
    let started = std::time::Instant::now();
    let request: Request = serde_json::from_reader(io::stdin().lock()).map_err(io::Error::other)?;
    let top_k = request.top_k;
    let root = std::env::current_dir()?;
    let reply = search(&root, request).map_err(report);
    if let Ok(result) = &reply {
        let usage = crate::usage_record(&repository_hash(&root), started, top_k, result);
        if let Ok(line) = serde_json::to_string(&usage) {
            // The launcher owns stderr retention. Worker supervision covers a stalled sink.
            let _ = writeln!(io::stderr().lock(), "{line}");
        }
    }
    let mut stdout = io::stdout().lock();
    serde_json::to_writer(&mut stdout, &reply).map_err(io::Error::other)?;
    stdout.flush()
}

fn search(root: &Path, request: Request) -> io::Result<SearchOutcome> {
    let limits = Limits::read()?;
    let cache = Cache::open(root, limits.wait)?;
    let key = repository_hash(root);
    let index = cache.index(&key, &limits)?;
    let result = delta::search(
        root,
        &request.query,
        request.top_k,
        request.path.as_deref(),
        &index,
    );
    match result {
        Err(e) if e.kind() == io::ErrorKind::InvalidData => {
            index.quarantine()?;
            Err(fault(
                "index_quarantined",
                "SQLite index failed validation and was isolated; retry to rebuild",
            ))
        }
        Err(e) if capacity_error(&e) => {
            cache.reclaim_quarantines(&key)?;
            Err(e)
        }
        result => result,
    }
}

pub(crate) fn prune(root: &Path) -> io::Result<()> {
    let root = root.canonicalize()?;
    let cache = Cache::open(&root, Duration::ZERO).map_err(|e| io::Error::other(report(e)))?;
    cache
        .prune(&repository_hash(&root))
        .map_err(|e| io::Error::other(report(e)))
}

pub(super) fn die_with_parent(command: &mut std::process::Command) {
    let parent = std::process::id();
    // Only async-signal-safe system calls run between fork and exec.
    unsafe {
        command.pre_exec(move || {
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) != 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::getppid() as u32 != parent {
                return Err(io::Error::from_raw_os_error(libc::ESRCH));
            }
            Ok(())
        });
    }
}

pub(crate) async fn run(
    root: &Path,
    request: Request,
    timeout: Duration,
    admission: (
        tokio::sync::OwnedMutexGuard<()>,
        tokio::sync::OwnedSemaphorePermit,
    ),
) -> Reply {
    let mut command = std::process::Command::new(std::env::current_exe().map_err(report)?);
    command
        .arg("--sqlite-worker")
        .current_dir(root)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .process_group(0);
    die_with_parent(&mut command);
    let mut child = tokio::process::Command::from(command)
        .kill_on_drop(true)
        .spawn()
        .map_err(report)?;
    let mut input = child.stdin.take().expect("piped stdin");
    let mut output = child.stdout.take().expect("piped stdout");
    let mut data = Vec::new();
    let exchange = async {
        let request = serde_json::to_vec(&request).map_err(io::Error::other)?;
        input.write_all(&request).await?;
        drop(input);
        output.read_to_end(&mut data).await?;
        Ok::<_, io::Error>(())
    };
    let deadline = tokio::time::Instant::now() + timeout;
    let completed = tokio::time::timeout_at(deadline, async {
        let sent = exchange.await;
        child.wait().await.map(|status| (status, sent))
    })
    .await;
    match completed {
        Ok(Ok((status, _))) if !status.success() => {
            Err(format!("worker_terminated: SQLite search worker exited ({status}, signal {:?}); retry after checking resource limits", status.signal()))
        }
        Ok(Ok((_, sent))) => {
            sent.map_err(report)?;
            serde_json::from_slice(&data).map_err(|_| "worker_protocol: invalid SQLite worker response".to_string())?
        }
        Ok(Err(e)) => Err(report(e)),
        Err(_) => {
            if let Some(pid) = child.id() {
                // The unreaped direct child owns this process group, including git ls-files.
                unsafe { libc::kill(-(pid as i32), libc::SIGKILL) };
            }
            tokio::spawn(async move {
                // If the kernel delays termination, keep the local permit until the worker is reaped.
                let _admission = admission;
                let _ = child.wait().await;
            });
            Err("search_timeout: SQLite search exceeded its deadline; worker termination signaled".to_string())
        }
    }
}
