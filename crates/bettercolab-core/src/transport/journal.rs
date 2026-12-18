//! An allocation nonce outlives the process. The record cannot supply a URL,
//! endpoint ID, command, token or arbitrary request parameter. Recovery uses
//! the same authorized Google account, GETs this nonce and releases only the
//! endpoint returned by Google. A second process cannot claim a live lease.
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File, OpenOptions},
    path::{Path, PathBuf},
};
use uuid::Uuid;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Record {
    pub nonce: Uuid,
    pub tier: String,
    pub high_mem: bool,
    pub account_sha256: String,
}
pub(super) struct Journal {
    path: PathBuf,
    _lock: File,
}
impl Journal {
    pub fn path(dir: &Path) -> PathBuf {
        dir.join("colab-lease.json")
    }
    pub fn acquire(dir: &Path) -> Result<Self> {
        fs::create_dir_all(dir)?;
        let lock = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(dir.join("colab-lease.lock"))?;
        lock.try_lock()
            .context("Another process is managing this assignment")?;
        Ok(Self {
            path: Self::path(dir),
            _lock: lock,
        })
    }
    pub fn reserve(&self, record: &Record) -> Result<()> {
        let tmp =
            tempfile::NamedTempFile::new_in(self.path.parent().context("No lease directory")?)?;
        serde_json::to_writer(tmp.as_file(), record)?;
        tmp.as_file().sync_all()?;
        tmp.persist_noclobber(&self.path)
            .context("Reconcile previous assignment first")?;
        Ok(())
    }
    pub fn read(&self, owner: &str) -> Result<Record> {
        let meta = fs::symlink_metadata(&self.path)?;
        ensure!(
            meta.file_type().is_file() && meta.len() <= 1024,
            "Invalid Colab lease file"
        );
        let record: Record = serde_json::from_slice(&fs::read(&self.path)?)?;
        ensure!(
            owner == record.account_sha256,
            "Sign back in to the original Google account before releasing its runtime"
        );
        Ok(record)
    }
    pub fn clear(&self) -> Result<()> {
        match fs::remove_file(&self.path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            other => Ok(other?),
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn interrupted_lease_is_exclusive_and_account_bound() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let lease = Journal::acquire(dir.path())?;
        let nonce = Uuid::new_v4();
        lease.reserve(&Record {
            nonce,
            tier: "T4".into(),
            high_mem: false,
            account_sha256: "identity-hash".into(),
        })?;
        assert!(Journal::acquire(dir.path()).is_err());
        drop(lease);
        let recovered = Journal::acquire(dir.path())?;
        assert!(recovered.read("different-account").is_err());
        assert_eq!(recovered.read("identity-hash")?.nonce, nonce);
        recovered.clear()?;
        assert!(!Journal::path(dir.path()).exists());
        Ok(())
    }
}
