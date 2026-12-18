//! App-owned file operations: no recursive directory deletion, no globs,
//! no symlinks/reparse points. Hold the parent directory during each operation.
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs, io,
    path::{Component, Path, PathBuf},
};

fn link(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        meta.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        meta.file_type().is_symlink()
    }
}

// Canonicalize existing ancestors even when the configured output directory
// has not yet been created; dangling links and dot-dot fail closed.
fn prospective(path: &Path) -> Result<PathBuf> {
    ensure!(
        path.is_absolute() && !path.components().any(|c| c == Component::ParentDir),
        "unsafe path"
    );
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(fs::canonicalize(path)?),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            Ok(prospective(path.parent().context("missing parent")?)?
                .join(path.file_name().context("invalid name")?))
        }
        Err(e) => Err(e.into()),
    }
}
fn comparable(path: &Path) -> Result<PathBuf> {
    let p = prospective(path)?;
    #[cfg(windows)]
    {
        Ok(PathBuf::from(p.to_string_lossy().to_lowercase()))
    }
    #[cfg(not(windows))]
    {
        Ok(p)
    }
}
pub(crate) fn disjoint(a: &Path, b: &Path) -> Result<()> {
    let a = comparable(a)?;
    let b = comparable(b)?;
    ensure!(
        !a.starts_with(&b) && !b.starts_with(&a),
        "protected output overlaps cleanup target"
    );
    Ok(())
}

pub(crate) struct Dir {
    pub path: PathBuf,
    #[cfg(unix)]
    _fd: std::os::fd::OwnedFd,
    #[cfg(windows)]
    _handles: Vec<fs::File>,
}
impl Dir {
    pub fn open(path: &Path, create: bool) -> Result<Option<Self>> {
        ensure!(
            path.is_absolute() && !path.components().any(|p| p == Component::ParentDir),
            "unsafe directory"
        );
        #[cfg(unix)]
        {
            use rustix::fs::{mkdirat, open, openat, Mode, OFlags};
            use std::os::fd::AsRawFd;
            let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
            let mut fd = open("/", flags, Mode::empty())?;
            for c in path.components() {
                let Component::Normal(name) = c else { continue };
                fd = match openat(&fd, name, flags, Mode::empty()) {
                    Ok(f) => f,
                    Err(rustix::io::Errno::NOENT) if !create => return Ok(None),
                    Err(rustix::io::Errno::NOENT) => {
                        match mkdirat(&fd, name, Mode::RWXU) {
                            Ok(_) | Err(rustix::io::Errno::EXIST) => (),
                            Err(e) => return Err(e.into()),
                        }
                        openat(&fd, name, flags, Mode::empty())?
                    }
                    Err(e) => return Err(e.into()),
                };
            }
            let fd_root = if cfg!(any(target_os = "linux", target_os = "android")) {
                "/proc/self/fd"
            } else {
                "/dev/fd"
            };
            let anchored = Path::new(fd_root).join(fd.as_raw_fd().to_string());
            ensure!(anchored.is_dir(), "directory handles not available");
            Ok(Some(Self {
                path: anchored,
                _fd: fd,
            }))
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            let mut handles = Vec::new();
            let mut at = PathBuf::new();
            for c in path.components() {
                at.push(c.as_os_str());
                if !matches!(c, Component::Normal(_)) {
                    continue;
                }
                let open = || {
                    fs::OpenOptions::new()
                        .read(true)
                        .share_mode(1 | 2) // disallow removal/rename while this parent is in use
                        .custom_flags(0x02000000 | 0x00200000) // BACKUP_SEMANTICS | OPEN_REPARSE_POINT
                        .open(&at)
                };
                let handle = match open() {
                    Ok(f) => f,
                    Err(e) if e.kind() == io::ErrorKind::NotFound && !create => return Ok(None),
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {
                        match fs::create_dir(&at) {
                            Ok(()) => (),
                            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
                            Err(e) => return Err(e.into()),
                        }
                        open()?
                    }
                    Err(e) => return Err(e.into()),
                };
                let meta = handle.metadata()?;
                ensure!(meta.is_dir() && !link(&meta), "unsafe directory");
                handles.push(handle);
            }
            Ok(Some(Self {
                path: at,
                _handles: handles,
            }))
        }
    }
    fn identity(&self, name: &str) -> Result<Option<(u64, u64, u64)>> {
        let p = self.path.join(name);
        match fs::symlink_metadata(&p) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
            Ok(meta) => {
                ensure!(meta.is_file() && !link(&meta), "unsafe file");
                #[cfg(unix)]
                {
                    use std::os::unix::fs::MetadataExt;
                    ensure!(meta.nlink() == 1, "refusing multiply linked file");
                    Ok(Some((meta.dev(), meta.ino(), meta.len())))
                }
                #[cfg(windows)]
                {
                    use std::os::windows::fs::OpenOptionsExt;
                    let f = fs::OpenOptions::new()
                        .access_mode(0x80)
                        .custom_flags(0x00200000)
                        .open(p)?;
                    let held = f.metadata()?;
                    ensure!(held.is_file() && !link(&held), "unsafe file");
                    let m = winapi_util::file::information(&f)?;
                    ensure!(m.number_of_links() == 1, "refusing multiply linked file");
                    Ok(Some((
                        m.volume_serial_number(),
                        m.file_index(),
                        m.file_size(),
                    )))
                }
            }
            Err(e) => Err(e.into()),
        }
    }
    pub fn regular(&self, name: &str) -> Result<Option<u64>> {
        Ok(self.identity(name)?.map(|v| v.2))
    }
    pub fn digest(&self, name: &str) -> Result<String> {
        let mut opts = fs::OpenOptions::new();
        opts.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.custom_flags(rustix::fs::OFlags::NOFOLLOW.bits() as i32);
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            opts.custom_flags(0x00200000);
        }
        let mut f = opts.open(self.path.join(name))?;
        let meta = f.metadata()?;
        ensure!(meta.is_file() && !link(&meta), "unsafe file");
        let mut hash = Sha256::new();
        io::copy(&mut f, &mut hash)?;
        Ok(hex::encode(hash.finalize()))
    }
}

pub(crate) fn selection(input: &Value) -> Result<Vec<(PathBuf, String)>> {
    let state = Path::new(input["stateDir"].as_str().context("stateDir")?);
    let root = state.join("models");
    disjoint(
        &root,
        Path::new(
            input["config"]["localOutputDir"]
                .as_str()
                .context("outputDir")?,
        ),
    )?;
    let model = input["manifest"]["id"].as_str().context("model id")?;
    let variant = input["variant"]["id"].as_str().context("variant id")?;
    let mut paths = vec![];
    for f in input["variant"]["files"].as_array().context("files")? {
        let rel = f["driveRelativePath"].as_str().context("relative path")?;
        let parts: Vec<_> = rel.split('/').collect();
        let name = f["filename"].as_str().context("filename")?;
        ensure!(
            parts.len() >= 3
                && parts[0] == model
                && parts[1] == variant
                && parts.last() == Some(&name)
                && parts.iter().all(|p| crate::deploy::atom(p).is_ok()),
            "unmanaged model path"
        );
        let mut parent = root.clone();
        for part in &parts[..parts.len() - 1] {
            parent.push(part);
        }
        paths.push((parent, name.into()));
    }
    Ok(paths)
}
pub(crate) const SUFFIXES: [&str; 4] = ["", ".part", ".tmp", ".aria2"];

pub(crate) struct Plan(Vec<(Dir, String, (u64, u64, u64))>);
impl Plan {
    pub fn new() -> Self {
        Self(Vec::new())
    }
    pub fn add(&mut self, dir: &Path, name: &str) -> Result<()> {
        if let Some(dir) = Dir::open(dir, false)? {
            if let Some(identity) = dir.identity(name)? {
                self.0.push((dir, name.into(), identity));
            }
        }
        Ok(())
    }
    pub fn apply(self) -> Result<(u64, u64)> {
        let mut n = 0;
        let mut bytes = 0u64;
        for (dir, name, expected) in self.0 {
            ensure!(
                dir.identity(&name)? == Some(expected),
                "file changed since preflight"
            );
            fs::remove_file(dir.path.join(&name))?;
            n += 1;
            bytes = bytes
                .checked_add(expected.2)
                .context("byte count overflow")?;
        }
        Ok((n, bytes))
    }
}
pub(crate) fn plan(input: &Value, only: bool) -> Result<Plan> {
    let mut out = Plan::new();
    for (dir, name) in selection(input)? {
        if only {
            if let Some(parent) = Dir::open(&dir, false)? {
                parent.regular(&name)?; // reject a protected/nonregular final before touching residuals
            }
        }
        for suffix in SUFFIXES {
            if only && suffix.is_empty() {
                continue;
            }
            out.add(&dir, &format!("{name}{suffix}"))?;
        }
    }
    Ok(out)
}

pub(crate) fn stats(input: &Value) -> Result<Value> {
    let mut rows = vec![];
    let files = input["variant"]["files"].as_array().context("files")?;
    for ((parent, name), f) in selection(input)?.into_iter().zip(files) {
        let mut row = json!({"fileId":f["id"],"exists": false,"actualBytes":0,"hasPartFile":false});
        if let Some(dir) = Dir::open(&parent, false)? {
            if let Some(n) = dir.regular(&name)? {
                row["exists"] = json!(true);
                row["actualBytes"] = json!(n);
                if Some(n) == f["sizeBytes"].as_u64() && f["sha256"].is_string() {
                    row["sha256"] = json!(dir.digest(&name)?);
                }
            }
            for s in &SUFFIXES[1..] {
                if let Some(n) = dir.regular(&format!("{name}{s}"))? {
                    row["hasPartFile"] = json!(true);
                    if *s == ".part" {
                        row["partialBytes"] = json!(n);
                    }
                }
            }
        }
        rows.push(row);
    }
    Ok(Value::Array(rows))
}
pub(crate) fn temp_cleanup(state: &Path, output: &Path) -> Result<Plan> {
    let mut plan = Plan::new();
    // Engine caches only UUID-named generation tickets on disk; user content,
    // active OAuth credentials, crash-recovery journals and model weights stay.
    for item in fs::read_dir(state)? {
        let name = item?.file_name();
        let Some(name) = name.to_str() else { continue };
        let Some(id) = name.strip_prefix(".bc-ticket-") else {
            continue;
        };
        let Ok(uuid) = uuid::Uuid::parse_str(id) else {
            continue;
        };
        if id != uuid.hyphenated().to_string() {
            continue;
        }
        disjoint(&state.join(name), output)?;
        plan.add(state, name)?;
    }
    Ok(plan)
}
