//! The rules for deleting a declared root. Every doubt keeps the root.

use std::collections::HashMap;
use std::ffi::OsString;
use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use crate::daemon_registration::manifest;
use crate::daemon_registration::protocol::{
    CacheManifest, CacheRoot, CacheRootKind, StorageDisposition,
};
use crate::daemon_registration::retention::{Lease, Retention};

/// Age after which an abandoned temporary manifest is removed.
const STALE_TEMP_AGE: Duration = Duration::from_secs(24 * 60 * 60);

/// Why a root was left alone.
#[derive(Debug)]
pub(crate) enum Keep {
    Unclassified,
    Shared,
    Protected,
    UnsafePath,
    Overlap,
    LeaseHeld,
    LeaseUnreadable(io::Error),
    Missing,
    Failed(io::Error),
}

impl std::fmt::Display for Keep {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Unclassified => f.write_str("root is not declared per-version"),
            Self::Shared => f.write_str("root is shared across versions"),
            Self::Protected => f.write_str("root disposition or kind is not prunable"),
            Self::UnsafePath => f.write_str("path is a symlink or outside its state root"),
            Self::Overlap => f.write_str("path overlaps another declared root or lease"),
            Self::LeaseHeld => f.write_str("lease is held"),
            Self::LeaseUnreadable(error) => write!(f, "lease cannot be checked: {error}"),
            Self::Missing => f.write_str("root does not exist"),
            Self::Failed(error) => write!(f, "removal failed: {error}"),
        }
    }
}

/// The per-version declaration that allows `root` to be considered at all.
pub(crate) fn per_version(root: &CacheRoot) -> Result<(PathBuf, PathBuf), Keep> {
    let protected_disposition = [
        StorageDisposition::NeverPrune,
        StorageDisposition::PreserveAcrossUninstall,
        StorageDisposition::PruneOnCrash,
    ]
    .iter()
    .any(|value| root.disposition == *value as i32);
    let protected_kind = [CacheRootKind::CacheConfig, CacheRootKind::CacheSecrets]
        .iter()
        .any(|value| root.kind == *value as i32);
    if protected_disposition || protected_kind {
        return Err(Keep::Protected);
    }
    match Retention::of(root) {
        Some(Retention::PerVersion { lease, state_root }) => Ok((lease, state_root)),
        Some(Retention::Shared) => Err(Keep::Shared),
        None => Err(Keep::Unclassified),
    }
}

/// Every record in a registry, including other hosts' and earlier boots'.
///
/// Records from other hosts are never selected, but they still protect the
/// paths they name.
pub(crate) struct Registry {
    dir: PathBuf,
    pub(crate) records: Vec<CacheManifest>,
    /// Leases taken this pass, kept so sibling roots can share one.
    leases: HashMap<PathBuf, Lease>,
}

impl Registry {
    pub(crate) fn load(dir: &Path) -> Self {
        let records = manifest::scan_central(dir)
            .into_iter()
            .filter_map(|entry| entry.result.ok())
            .collect();
        Self {
            dir: dir.to_path_buf(),
            records,
            leases: HashMap::new(),
        }
    }

    /// Let go of the leases taken so far.
    pub(crate) fn release_leases(&mut self) {
        self.leases.clear();
    }

    /// Check one root of `records[record]` and, when `confirm`, delete it.
    ///
    /// The boot id is deliberately ignored: only the lease proves liveness.
    pub(crate) fn reclaim(
        &mut self,
        record: usize,
        root: usize,
        confirm: bool,
    ) -> Result<(), Keep> {
        let declared = &self.records[record].roots[root];
        let (lease_path, state_root) = per_version(declared)?;
        let path = PathBuf::from(&declared.path);
        let aside = aside_path(&path).ok_or(Keep::UnsafePath)?;
        // An earlier pass stopped between the rename and the delete.
        let interrupted = !path.exists() && aside.exists();
        let target = if interrupted { &aside } else { &path };
        check_path(target, &state_root)?;
        if self.overlaps(record, &path) {
            return Err(Keep::Overlap);
        }
        if interrupted {
            if confirm {
                remove(&aside).map_err(Keep::Failed)?;
            }
            return Ok(());
        }
        if !self.leases.contains_key(&lease_path) {
            let lease = Lease::try_existing(&lease_path)
                .map_err(Keep::LeaseUnreadable)?
                .ok_or(Keep::LeaseHeld)?;
            self.leases.insert(lease_path.clone(), lease);
        }
        if !confirm {
            return Ok(());
        }
        if aside.exists() {
            check_path(&aside, &state_root)?;
            remove(&aside).map_err(Keep::Failed)?;
        }
        if fs::rename(&path, &aside).is_err() {
            // Windows refuses to rename a directory holding the locked lease.
            // Let go and retry: the rename still fails if a daemon has since
            // opened anything inside.
            if lease_path.starts_with(&path) {
                self.leases.remove(&lease_path);
            }
            fs::rename(&path, &aside).map_err(Keep::Failed)?;
        }
        remove(&aside).map_err(Keep::Failed)
    }

    /// Whether deleting `candidate` would take something another claim names.
    fn overlaps(&self, record: usize, candidate: &Path) -> bool {
        let candidate = resolve(candidate);
        if resolve(&self.dir).starts_with(&candidate) {
            return true;
        }
        self.records.iter().enumerate().any(|(index, other)| {
            other.roots.iter().any(|root| {
                let path = resolve(Path::new(&root.path));
                let declared = per_version(root);
                if index == record {
                    return path.starts_with(&candidate) && declared.is_err();
                }
                let holds_lease = declared
                    .as_ref()
                    .is_ok_and(|(lease, _)| resolve(lease).starts_with(&candidate));
                path.starts_with(&candidate)
                    || holds_lease
                    || (candidate.starts_with(&path) && declared.is_ok())
            })
        })
    }
}

/// `path` must be a real file or directory strictly inside `state_root`.
fn check_path(path: &Path, state_root: &Path) -> Result<(), Keep> {
    let plain = |p: &Path| {
        p.is_absolute()
            && p.parent().is_some()
            && !p.components().any(|c| c == Component::ParentDir)
    };
    if !plain(path) || !plain(state_root) {
        return Err(Keep::UnsafePath);
    }
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Err(Keep::Missing),
        Err(error) => return Err(Keep::Failed(error)),
    };
    if metadata.file_type().is_symlink() {
        return Err(Keep::UnsafePath);
    }
    let real = fs::canonicalize(path).map_err(Keep::Failed)?;
    let real_state = fs::canonicalize(state_root).map_err(Keep::Failed)?;
    if real == real_state || !real.starts_with(&real_state) {
        return Err(Keep::UnsafePath);
    }
    Ok(())
}

fn resolve(path: &Path) -> PathBuf {
    fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf())
}

/// Sibling name a root is renamed to before it is deleted.
pub(crate) fn aside_path(path: &Path) -> Option<PathBuf> {
    let mut name = OsString::from(".");
    name.push(path.file_name()?);
    name.push(".rp-retired");
    Some(path.with_file_name(name))
}

fn remove(path: &Path) -> io::Result<()> {
    if fs::symlink_metadata(path)?.is_dir() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

/// Temporary manifest files whose writer has evidently died.
pub(crate) fn stale_temp_manifests(registry_dir: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(registry_dir) else {
        return Vec::new();
    };
    let mut stale: Vec<PathBuf> = entries
        .flatten()
        .filter(|entry| {
            let name = entry.file_name();
            let name = name.to_string_lossy();
            name.starts_with('.') && name.contains(".pb.tmp-")
        })
        // `DirEntry::metadata` does not follow symlinks.
        .filter(|entry| {
            entry.metadata().is_ok_and(|metadata| {
                metadata.is_file()
                    && metadata
                        .modified()
                        .ok()
                        .and_then(|modified| modified.elapsed().ok())
                        .is_some_and(|age| age >= STALE_TEMP_AGE)
            })
        })
        .map(|entry| entry.path())
        .collect();
    stale.sort();
    stale
}
