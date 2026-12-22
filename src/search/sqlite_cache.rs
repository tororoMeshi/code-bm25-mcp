use super::sqlite_ops::{fault, Limits};
use std::{
    ffi::CString,
    fs::{self, File, Metadata, OpenOptions},
    io,
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Component, Path, PathBuf},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const STORE: &str = "code-bm25-mcp-sqlite-v1";
const DB: &str = "index.sqlite";
const JOURNAL: &str = "index.sqlite-journal";
const TTL: Duration = Duration::from_secs(24 * 3600);
const MAX_TREES: usize = 256;
const OVERHEAD: u64 = 8 << 20;
const RESERVATION_FACTOR: u64 = 4;

fn unsafe_cache(message: &str) -> io::Error {
    fault("unsafe_cache", message)
}

fn owner() -> u32 {
    // get euid of the account running this worker.
    unsafe { libc::geteuid() }
}

fn validate_dir(meta: &Metadata, mode: u32) -> io::Result<()> {
    if !meta.is_dir() || meta.uid() != owner() || meta.mode() & 0o7777 != mode {
        return Err(unsafe_cache(
            "cache directory must be owned by the user and have mode 0700",
        ));
    }
    Ok(())
}

fn validate_file(meta: &Metadata) -> io::Result<()> {
    if !meta.is_file()
        || meta.uid() != owner()
        || meta.mode() & 0o7777 != 0o600
        || meta.nlink() != 1
    {
        return Err(unsafe_cache(
            "cache file must be a user-owned, single-link regular file with mode 0600",
        ));
    }
    Ok(())
}

struct Dir(File);

impl Dir {
    fn path(&self) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}", self.0.as_raw_fd()))
    }

    fn child(&self, name: &str, create: bool) -> io::Result<Self> {
        let name = CString::new(name).map_err(io::Error::other)?;
        let fd = self.0.as_raw_fd();
        let open = || {
            // The parent fd stays open and name is a single component.
            let child = unsafe {
                libc::openat(
                    fd,
                    name.as_ptr(),
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                )
            };
            if child >= 0 {
                // openat returned an owned descriptor.
                Ok(Self(unsafe { File::from_raw_fd(child) }))
            } else {
                Err(io::Error::last_os_error())
            }
        };
        match open() {
            Err(e) if create && e.kind() == io::ErrorKind::NotFound => {
                // mkdirat also acts on exactly one component of this parent.
                if unsafe { libc::mkdirat(fd, name.as_ptr(), 0o700) } != 0 {
                    let e = io::Error::last_os_error();
                    if e.kind() != io::ErrorKind::AlreadyExists {
                        return Err(e);
                    }
                }
                open().map_err(cache_path_error)
            }
            result => result.map_err(cache_path_error),
        }
    }

    fn private_child(&self, name: &str, create: bool) -> io::Result<Self> {
        let child = self.child(name, create)?;
        let meta = child.0.metadata()?;
        validate_dir(&meta, 0o700)?;
        if meta.dev() != self.0.metadata()?.dev() {
            return Err(unsafe_cache(
                "managed cache directories must use the same filesystem",
            ));
        }
        Ok(child)
    }

    fn file(&self, name: &str, create: bool) -> io::Result<File> {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(create)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(self.path().join(name))
            .map_err(cache_path_error)?;
        validate_file(&file.metadata()?)?;
        self.check_identity(name, &file)?;
        Ok(file)
    }

    fn check_identity(&self, name: &str, file: &File) -> io::Result<()> {
        let path = fs::symlink_metadata(self.path().join(name))?;
        let open = file.metadata()?;
        if path.dev() != open.dev()
            || path.ino() != open.ino()
            || path.dev() != self.0.metadata()?.dev()
        {
            return Err(unsafe_cache(
                "cache object was replaced or is on a different filesystem",
            ));
        }
        Ok(())
    }

    fn names(&self) -> io::Result<Vec<String>> {
        fs::read_dir(self.path())?
            .map(|entry| {
                entry?
                    .file_name()
                    .into_string()
                    .map_err(|_| unsafe_cache("unexpected cache file name"))
            })
            .collect()
    }

    fn require_local_fs(&self) -> io::Result<()> {
        let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
        // fstatfs initializes stat on success.
        if unsafe { libc::fstatfs(self.0.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        let stat = unsafe { stat.assume_init() };
        const XFS_MAGIC: u32 = 0x5846_5342;
        const EXT_MAGIC: u32 = libc::EXT4_SUPER_MAGIC as u32;
        const BTRFS_MAGIC: u32 = libc::BTRFS_SUPER_MAGIC as u32;
        const TMPFS_MAGIC: u32 = libc::TMPFS_MAGIC as u32;
        match stat.f_type as u32 {
            EXT_MAGIC | XFS_MAGIC | BTRFS_MAGIC | TMPFS_MAGIC => Ok(()),
            _ => Err(unsafe_cache(
                "SQLite cache requires ext2/3/4, XFS, Btrfs, or tmpfs",
            )),
        }
    }
}

fn cache_path_error(error: io::Error) -> io::Error {
    if matches!(
        error.raw_os_error(),
        Some(libc::ELOOP | libc::ENOTDIR | libc::EACCES | libc::EPERM)
    ) {
        return unsafe_cache("cache path has a symlink, invalid type, or inaccessible component");
    }
    error
}

fn cache_base(path: &Path) -> io::Result<Dir> {
    if !path.is_absolute() || path == Path::new("/") {
        return Err(unsafe_cache(
            "cache base must be an absolute user-owned directory",
        ));
    }
    let mut dir = Dir(File::open("/")?);
    let mut parts = path.components().skip(1).peekable();
    while let Some(part) = parts.next() {
        let Component::Normal(part) = part else {
            return Err(unsafe_cache("cache base cannot contain parent components"));
        };
        let part = part
            .to_str()
            .ok_or_else(|| unsafe_cache("cache base must be UTF-8"))?;
        dir = dir.child(part, true)?;
        let meta = dir.0.metadata()?;
        let last = parts.peek().is_none();
        let trusted_owner = meta.uid() == owner() || (!last && meta.uid() == 0);
        let sticky_system_dir = !last && meta.uid() == 0 && meta.mode() & libc::S_ISVTX != 0;
        if !trusted_owner || (meta.mode() & 0o022 != 0 && !sticky_system_dir) {
            return Err(unsafe_cache("cache base requires trusted ownership and non-writable ancestors (except root-owned sticky directories)"));
        }
    }
    Ok(dir)
}

fn lock(dir: &Dir, wait: Duration) -> io::Result<File> {
    let file = dir.file("lock", true)?;
    if file.metadata()?.len() != 0 {
        return Err(unsafe_cache("SQLite cache lock must be empty"));
    }
    let started = Instant::now();
    loop {
        // The descriptor stays open until the operation finishes.
        if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
            dir.check_identity("lock", &file)?;
            validate_file(&file.metadata()?)?;
            return Ok(file);
        }
        let error = io::Error::last_os_error();
        if !matches!(
            error.kind(),
            io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
        ) {
            return Err(error);
        }
        let left = wait.saturating_sub(started.elapsed());
        if left.is_zero() {
            return Err(fault(
                "cache_busy",
                "SQLite cache lock wait expired; retry later",
            ));
        }
        std::thread::sleep(left.min(Duration::from_millis(20)));
    }
}

pub(super) struct Cache {
    store: Dir,
    path: PathBuf,
    _lock: File,
}

pub(super) struct Index<'a> {
    tree: Dir,
    _cache: &'a Cache,
    pub(super) file: PathBuf,
    pub(super) db_limit: u64,
}

impl Cache {
    pub(super) fn open(root: &Path, wait: Duration) -> io::Result<Self> {
        let base = std::env::var_os("XDG_CACHE_HOME")
            .filter(|value| !value.is_empty())
            .map(PathBuf::from)
            .or_else(dirs::cache_dir)
            .ok_or_else(|| unsafe_cache("cache base is unavailable"))?;
        let path = base.join(STORE);
        if path.starts_with(root) {
            return Err(unsafe_cache(
                "SQLite cache must be outside the indexed working tree",
            ));
        }
        // The worker/prune process is single threaded. SQLite inherits this for journals.
        unsafe { libc::umask(0o077) };
        let base = cache_base(&base)?;
        base.require_local_fs()?;
        let store = base.private_child(STORE, true)?;
        let lock = lock(&store, wait)?;
        base.check_identity(STORE, &store.0)?;
        Ok(Self {
            store,
            path,
            _lock: lock,
        })
    }

    pub(super) fn index(&self, key: &str, limits: &Limits) -> io::Result<Index<'_>> {
        self.clean_temp()?;
        // SQLite may consult this for VFS temporary files. No other thread changes the environment.
        std::env::set_var("SQLITE_TMPDIR", self.path.join("tmp"));

        let mut usage = self.inventory(key, false)?;
        let mut db_limit = self.budget(&usage, limits)?;
        // Reclaim diagnostic generations before rejecting a request for space.
        if db_limit < usage.active.logical.max(64 << 10) {
            usage = self.inventory(key, true)?;
            db_limit = self.budget(&usage, limits)?;
        }
        if db_limit < usage.active.logical.max(64 << 10) {
            return Err(fault("capacity", "SQLite cache capacity or filesystem reserve exhausted; free space or adjust the trial budget"));
        }
        if !usage.current && usage.trees >= MAX_TREES {
            return Err(fault(
                "capacity",
                "SQLite cache tree limit reached; prune a retired tree",
            ));
        }
        let tree = self.store.private_child(key, true)?;
        let active = tree.private_child("active", true)?;
        active.file(DB, true)?;
        let active_path = self.path.join(key).join("active");
        let anchored = active.0.metadata()?;
        let named = fs::symlink_metadata(&active_path)?;
        if !named.is_dir() || named.dev() != anchored.dev() || named.ino() != anchored.ino() {
            return Err(unsafe_cache("active cache directory was replaced"));
        }
        Ok(Index {
            tree,
            _cache: self,
            file: active_path.join(DB),
            db_limit,
        })
    }

    fn budget(&self, usage: &Usage, limits: &Limits) -> io::Result<u64> {
        let mut stat = std::mem::MaybeUninit::<libc::statvfs>::uninit();
        // fstatvfs initializes stat on success.
        if unsafe { libc::fstatvfs(self.store.0.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        let stat = unsafe { stat.assume_init() };
        let bytes = stat.f_bavail.saturating_mul(stat.f_frsize);
        let fs_budget = bytes
            .saturating_sub(limits.free)
            .saturating_add(usage.active.allocated);
        let envelope = fs_budget
            .min(limits.user.saturating_sub(usage.other))
            .min(limits.tree.saturating_sub(usage.tree_other));
        if usage.active.charged > envelope {
            return Ok(0);
        }
        Ok(envelope.saturating_sub(OVERHEAD) / RESERVATION_FACTOR)
    }

    fn inventory(&self, key: &str, reclaim_all: bool) -> io::Result<Usage> {
        let mut usage = Usage::default();
        for name in self.store.names()? {
            if matches!(name.as_str(), "lock" | "tmp") {
                continue;
            }
            if name.len() != 64
                || !name
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
            {
                return Err(unsafe_cache("unexpected SQLite cache tree name"));
            }
            let tree = self.store.private_child(&name, false)?;
            let current = name == key;
            let mut quarantines = Vec::new();
            for generation in tree.names()? {
                let dir = tree.private_child(&generation, false)?;
                let size = generation_size(&dir)?;
                if generation == "active" {
                    if current {
                        usage.active = size;
                    } else {
                        usage.other = usage.other.saturating_add(size.charged);
                    }
                } else if generation.starts_with("retired-") {
                    remove_generation(&tree, &generation)?;
                } else if generation.starts_with("quarantine-") {
                    let meta = dir.0.metadata()?;
                    quarantines.push((meta.modified()?, generation, size.charged));
                } else {
                    return Err(unsafe_cache("unexpected SQLite generation"));
                }
            }
            quarantines.sort_unstable();
            let newest = quarantines.pop();
            for (_, generation, _) in quarantines {
                remove_generation(&tree, &generation)?;
            }
            if let Some((created, generation, bytes)) = newest {
                if reclaim_all || created.elapsed().unwrap_or_default() >= TTL {
                    remove_generation(&tree, &generation)?;
                } else {
                    usage.other = usage.other.saturating_add(bytes);
                    if current {
                        usage.tree_other = usage.tree_other.saturating_add(bytes);
                    }
                }
            }
            if tree.names()?.is_empty() {
                fs::remove_dir(self.store.path().join(&name))?;
            } else {
                usage.current |= current;
                usage.trees += 1;
            }
        }
        Ok(usage)
    }

    pub(super) fn reclaim_quarantines(&self, key: &str) -> io::Result<()> {
        self.inventory(key, true)?;
        Ok(())
    }

    pub(super) fn prune(&self, key: &str) -> io::Result<()> {
        self.clean_temp()?;
        let tree = match self.store.private_child(key, false) {
            Ok(tree) => tree,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(e),
        };
        let generations = tree.names()?;
        for name in &generations {
            if name != "active" && !name.starts_with("quarantine-") && !name.starts_with("retired-")
            {
                return Err(unsafe_cache("unexpected SQLite generation"));
            }
            generation_size(&tree.private_child(name, false)?)?;
        }
        if generations.iter().any(|name| name == "active") {
            let retired = move_active(&tree, "retired")?;
            remove_generation(&tree, &retired)?;
        }
        for name in generations.iter().filter(|name| *name != "active") {
            remove_generation(&tree, name)?;
        }
        fs::remove_dir(self.store.path().join(key))
    }

    fn clean_temp(&self) -> io::Result<()> {
        let temp = self.store.private_child("tmp", true)?;
        for name in temp.names()? {
            if !name.starts_with("etilqs_") {
                return Err(unsafe_cache("unexpected SQLite temporary file"));
            }
            remove_file(&temp, &name)?;
        }
        Ok(())
    }
}

impl Index<'_> {
    pub(super) fn quarantine(&self) -> io::Result<()> {
        move_active(&self.tree, "quarantine")?;
        Ok(())
    }
}

#[derive(Default)]
struct Usage {
    active: Size,
    other: u64,
    tree_other: u64,
    trees: usize,
    current: bool,
}

#[derive(Default)]
struct Size {
    logical: u64,
    allocated: u64,
    charged: u64,
}

fn generation_size(dir: &Dir) -> io::Result<Size> {
    let mut size = Size::default();
    for name in dir.names()? {
        if !matches!(name.as_str(), DB | JOURNAL) {
            return Err(unsafe_cache("unexpected file in SQLite generation"));
        }
        let meta = fs::symlink_metadata(dir.path().join(&name))?;
        validate_file(&meta)?;
        if meta.dev() != dir.0.metadata()?.dev() {
            return Err(unsafe_cache("SQLite file is on a different filesystem"));
        }
        let allocated = meta.blocks().saturating_mul(512);
        if name == DB {
            size.logical = meta.len();
        }
        size.allocated = size.allocated.saturating_add(allocated.min(meta.len()));
        size.charged = size.charged.saturating_add(allocated.max(meta.len()));
    }
    Ok(size)
}

fn move_active(tree: &Dir, prefix: &str) -> io::Result<String> {
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?
        .as_nanos();
    let name = format!("{prefix}-{stamp}-{}", std::process::id());
    // Directory mtime normally reflects journal creation/removal, not when it was quarantined.
    // Retention uses the rename timestamp below via the directory's new mtime.
    let active = tree.private_child("active", false)?;
    active.0.set_modified(SystemTime::now())?;
    fs::rename(tree.path().join("active"), tree.path().join(&name))?;
    Ok(name)
}

fn remove_file(dir: &Dir, name: &str) -> io::Result<()> {
    let path = dir.path().join(name);
    let meta = fs::symlink_metadata(&path)?;
    validate_file(&meta)?;
    if meta.dev() != dir.0.metadata()?.dev() {
        return Err(unsafe_cache("cache file is on a different filesystem"));
    }
    fs::remove_file(path)
}

fn remove_generation(tree: &Dir, name: &str) -> io::Result<()> {
    let dir = tree.private_child(name, false)?;
    generation_size(&dir)?;
    for file in dir.names()? {
        remove_file(&dir, &file)?;
    }
    fs::remove_dir(tree.path().join(name))
}
