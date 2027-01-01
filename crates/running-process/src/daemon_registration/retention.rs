//! What a daemon says may expire with its version.
//!
//! A root is only ever removed when its record declares it
//! [`Retention::PerVersion`] and the declared lease is free. Anything else,
//! including a root that declares nothing, is kept.
//!
//! The declaration travels in one entry of the frozen v1 `CacheRoot.labels`
//! map, so the schema and existing readers are unchanged. Keep it the only
//! label on that root: the v1 seal covers the encoded map, and a map with
//! more than one entry does not re-encode in a stable order.

use std::fs::{File, OpenOptions, TryLockError};
use std::io;
use std::path::{Path, PathBuf};
use std::time::Duration;

use crate::daemon_registration::protocol::CacheRoot;

const LABEL: &str = "running-process.retention";

/// How long [`Lease::acquire`] waits out a cleanup pass probing the lease.
const ACQUIRE_ATTEMPTS: u32 = 50;
const ACQUIRE_RETRY: Duration = Duration::from_millis(20);

/// Whether a root may expire together with the version that declared it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Retention {
    /// Owned by one service version and removable once that version is gone.
    PerVersion {
        /// File the daemon locks for as long as it runs. Prefer a path
        /// outside the root: Windows cannot rename a directory that holds an
        /// open file.
        lease: PathBuf,
        /// Directory that must strictly contain the root.
        state_root: PathBuf,
    },
    /// Used across versions; never expires.
    Shared,
}

impl Retention {
    /// A per-version root under `state_root`, guarded by `lease`.
    #[must_use]
    pub fn per_version(lease: impl Into<PathBuf>, state_root: impl Into<PathBuf>) -> Self {
        Self::PerVersion {
            lease: lease.into(),
            state_root: state_root.into(),
        }
    }

    /// Record this declaration on `root`.
    ///
    /// A path that is not UTF-8 or contains a newline cannot be recorded; the
    /// root then stays unclassified and is kept.
    pub fn declare(&self, root: &mut CacheRoot) {
        let value = match self {
            Self::Shared => Some("v1\nshared".to_string()),
            Self::PerVersion { lease, state_root } => {
                match (single_line(lease), single_line(state_root)) {
                    (Some(lease), Some(state_root)) => {
                        Some(format!("v1\nper-version\n{lease}\n{state_root}"))
                    }
                    _ => None,
                }
            }
        };
        match value {
            Some(value) => root.labels.insert(LABEL.to_string(), value),
            None => root.labels.remove(LABEL),
        };
    }

    /// The declaration recorded on `root`, if it has a readable one.
    #[must_use]
    pub fn of(root: &CacheRoot) -> Option<Self> {
        let mut lines = root.labels.get(LABEL)?.split('\n');
        if lines.next()? != "v1" {
            return None;
        }
        let retention = match lines.next()? {
            "shared" => Self::Shared,
            "per-version" => Self::per_version(lines.next()?, lines.next()?),
            _ => return None,
        };
        lines.next().is_none().then_some(retention)
    }
}

fn single_line(path: &Path) -> Option<&str> {
    path.to_str().filter(|text| !text.contains('\n'))
}

/// An exclusive lock on a lease file. Hold it for the daemon's lifetime;
/// dropping it, or the process exiting, frees it.
#[derive(Debug)]
pub struct Lease {
    _file: File,
}

impl Lease {
    /// Take the lease, creating the file and its directory if needed.
    ///
    /// Fails with [`io::ErrorKind::WouldBlock`] when another holder keeps it.
    pub fn acquire(path: impl AsRef<Path>) -> io::Result<Self> {
        let path = path.as_ref();
        for _ in 0..ACQUIRE_ATTEMPTS {
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent)?;
            }
            let file = OpenOptions::new()
                .read(true)
                .write(true)
                .create(true)
                .truncate(false)
                .open(path)?;
            match file.try_lock() {
                // A cleanup pass may have removed the file we opened.
                Ok(()) if path.exists() => return Ok(Self { _file: file }),
                Ok(()) => {}
                Err(TryLockError::WouldBlock) => std::thread::sleep(ACQUIRE_RETRY),
                Err(TryLockError::Error(error)) => return Err(error),
            }
        }
        Err(io::ErrorKind::WouldBlock.into())
    }

    /// Take the lease only if its file already exists and nobody holds it.
    #[cfg(feature = "client")]
    pub(crate) fn try_existing(path: &Path) -> io::Result<Option<Self>> {
        if !std::fs::symlink_metadata(path)?.is_file() {
            return Err(io::Error::other("lease is not a regular file"));
        }
        let file = OpenOptions::new().read(true).write(true).open(path)?;
        match file.try_lock() {
            Ok(()) => Ok(Some(Self { _file: file })),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(error)) => Err(error),
        }
    }
}
