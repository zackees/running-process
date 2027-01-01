//! Retired versions take their per-version state with them.
//!
//! A broker calls [`run`] periodically. Daemons only declare
//! ([`Retention`](super::retention::Retention)) and hold their
//! [`Lease`](super::retention::Lease); they delete nothing themselves.
//!
//! A version's per-version root is removed when all of these hold:
//!
//! - more than [`JanitorOptions::keep_previous`] newer versions of the same
//!   service have per-version state under the same state root,
//! - none of the record's leases is held,
//! - [`JanitorOptions::grace`] has passed since the version was last in use,
//! - the root passes the same path and overlap checks as `cleanup prune`.
//!
//! The record is removed last, so a pass that is killed at any point is
//! finished by a later one.

use std::collections::BTreeMap;
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::daemon_registration::manifest::{self, ManifestError};
use crate::daemon_registration::reclaim::{
    aside_path, per_version, stale_temp_manifests, Keep, Registry,
};
use crate::daemon_registration::retention::Lease;

/// Shortest grace period [`run`] will apply, whatever it is asked for.
pub const MIN_GRACE: Duration = Duration::from_secs(60 * 60);

/// Policy for one pass.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct JanitorOptions {
    /// Time since last use before a retired version is removed. A broker under
    /// disk pressure passes a shorter one; [`MIN_GRACE`] is the floor.
    pub grace: Duration,
    /// Superseded versions kept for rollback.
    pub keep_previous: usize,
}

impl Default for JanitorOptions {
    fn default() -> Self {
        Self {
            grace: Duration::from_secs(72 * 60 * 60),
            keep_previous: 1,
        }
    }
}

/// What one pass did. [`fmt::Display`] renders it as a single line.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct JanitorReport {
    /// Bytes in the roots that were deleted.
    pub freed_bytes: u64,
    /// Roots that were deleted.
    pub removed_roots: Vec<PathBuf>,
    /// Records removed because nothing of their version is left.
    pub removed_records: usize,
    /// Bytes of per-version roots left in place, by reason: `current`,
    /// `previous`, `lease-held`, `grace`, `overlap`, `unsafe-path`,
    /// `unverifiable` or `failed`.
    pub skipped_bytes: BTreeMap<&'static str, u64>,
}

impl fmt::Display for JanitorReport {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "janitor: freed {} bytes ({} roots, {} records); skipped",
            self.freed_bytes,
            self.removed_roots.len(),
            self.removed_records
        )?;
        if self.skipped_bytes.is_empty() {
            return f.write_str(" nothing");
        }
        for (reason, bytes) in &self.skipped_bytes {
            write!(f, " {reason}={bytes}")?;
        }
        Ok(())
    }
}

/// Run one pass over `registry_dir`, normally
/// [`manifest::central_registry_dir`].
///
/// # Errors
///
/// Fails when the registry exists but is not owner-private.
pub fn run(registry_dir: &Path, options: &JanitorOptions) -> Result<JanitorReport, ManifestError> {
    let mut report = JanitorReport::default();
    if !registry_dir.exists() {
        return Ok(report);
    }
    manifest::ensure_central_registry_dir(registry_dir)?;
    let mut registry = Registry::load(registry_dir);
    // Ranked once, before this pass deletes anything.
    let present = present_versions(&registry);
    let grace = options.grace.max(MIN_GRACE);

    for index in 0..registry.records.len() {
        if !registry.is_local(index) {
            continue;
        }
        let record = &registry.records[index];
        let roots: Vec<Declared> = record
            .roots
            .iter()
            .enumerate()
            .filter_map(|(root, declared)| {
                let (lease, state_root) = per_version(declared).ok()?;
                Some(Declared {
                    root,
                    path: PathBuf::from(&declared.path),
                    lease,
                    state_root: fs::canonicalize(state_root).ok(),
                })
            })
            .collect();
        if roots.is_empty() {
            continue;
        }

        let mut held = false;
        for declared in &roots {
            if matches!(Lease::try_existing(&declared.lease), Ok(None)) {
                held = true;
                // Grace runs from the last time the version was seen alive.
                Lease::touch(&declared.lease);
            }
        }
        let idle = roots
            .iter()
            .filter_map(|declared| fs::metadata(&declared.lease).ok()?.modified().ok())
            .chain([UNIX_EPOCH + Duration::from_millis(record.last_active_unix_ms)])
            .max()
            .and_then(|used| SystemTime::now().duration_since(used).ok())
            .unwrap_or_default();
        let version = version_key(&record.service_version);
        // Newer versions of this service that have state under `state_root`.
        let newer = |state_root: &Path| {
            let Some(version) = version else { return 0 };
            let mut newer: Vec<_> = present
                .iter()
                .filter(|other| {
                    other.service == record.service_name
                        && other.state_root == state_root
                        && other.version > version
                })
                .map(|other| other.version)
                .collect();
            newer.sort_unstable();
            newer.dedup();
            newer.len()
        };

        let mut retired = !held && idle >= grace;
        let mut selected = Vec::new();
        for declared in &roots {
            let rank = declared.state_root.as_deref().map_or(0, newer);
            retired &= rank > options.keep_previous;
            let interrupted =
                !declared.path.exists() && aside_path(&declared.path).is_some_and(|p| p.exists());
            if interrupted {
                // Already condemned by the pass that renamed it.
                let bytes = aside_path(&declared.path).map_or(0, |p| size_of(&p));
                selected.push((declared.root, declared.path.clone(), bytes));
                continue;
            }
            if !declared.path.exists() {
                continue;
            }
            let bytes = size_of(&declared.path);
            let skip = if held {
                Some("lease-held")
            } else if rank == 0 {
                Some("current")
            } else if rank <= options.keep_previous {
                Some("previous")
            } else if idle < grace {
                Some("grace")
            } else {
                None
            };
            match skip {
                Some(reason) => *report.skipped_bytes.entry(reason).or_default() += bytes,
                None => selected.push((declared.root, declared.path.clone(), bytes)),
            }
        }

        let indices: Vec<usize> = selected.iter().map(|(root, ..)| *root).collect();
        for (root, outcome) in registry.reclaim(index, &indices, true) {
            let Some((_, path, bytes)) = selected.iter().find(|(r, ..)| *r == root) else {
                continue;
            };
            match outcome {
                Ok(()) => {
                    report.freed_bytes += bytes;
                    report.removed_roots.push(path.clone());
                }
                Err(keep) => *report.skipped_bytes.entry(reason(&keep)).or_default() += bytes,
            }
        }

        if retired && registry.remove_record(index) {
            report.removed_records += 1;
        }
    }

    for path in stale_temp_manifests(registry_dir) {
        let _ = fs::remove_file(path);
    }
    Ok(report)
}

/// State roots the records of `registry_dir` declare, so a caller can see
/// how full their filesystems are.
#[cfg(feature = "broker-client")]
pub(crate) fn state_roots(registry_dir: &Path) -> Vec<PathBuf> {
    let registry = Registry::load(registry_dir);
    let mut roots: Vec<PathBuf> = registry
        .records
        .iter()
        .flat_map(|record| &record.roots)
        .filter_map(|root| Some(per_version(root).ok()?.1))
        .collect();
    roots.sort();
    roots.dedup();
    roots
}

struct Declared {
    root: usize,
    path: PathBuf,
    lease: PathBuf,
    state_root: Option<PathBuf>,
}

struct Present {
    service: String,
    version: VersionKey,
    state_root: PathBuf,
}

/// Versions of this machine that still have a per-version root on disk.
fn present_versions(registry: &Registry) -> Vec<Present> {
    let mut present = Vec::new();
    for (index, record) in registry.records.iter().enumerate() {
        let Some(version) = version_key(&record.service_version) else {
            continue;
        };
        if !registry.is_local(index) {
            continue;
        }
        for root in &record.roots {
            let Ok((_, state_root)) = per_version(root) else {
                continue;
            };
            let Ok(state_root) = fs::canonicalize(state_root) else {
                continue;
            };
            if Path::new(&root.path).exists() {
                present.push(Present {
                    service: record.service_name.clone(),
                    version,
                    state_root,
                });
            }
        }
    }
    present
}

/// `MAJOR.MINOR.PATCH`, with a release above its prereleases.
///
/// Prereleases of one core compare equal, so neither retires the other.
type VersionKey = (u64, u64, u64, bool);

fn version_key(version: &str) -> Option<VersionKey> {
    let version = version.split('+').next()?;
    let (core, release) = match version.split_once('-') {
        Some((core, _)) => (core, false),
        None => (version, true),
    };
    let mut parts = core.split('.').map(|part| part.parse().ok());
    let key = (parts.next()??, parts.next()??, parts.next()??, release);
    parts.next().is_none().then_some(key)
}

fn reason(keep: &Keep) -> &'static str {
    match keep {
        Keep::LeaseHeld => "lease-held",
        Keep::Overlap => "overlap",
        Keep::UnsafePath => "unsafe-path",
        Keep::LeaseUnreadable(_) => "unverifiable",
        _ => "failed",
    }
}

/// Bytes under `path`, without following symlinks.
fn size_of(path: &Path) -> u64 {
    let Ok(metadata) = fs::symlink_metadata(path) else {
        return 0;
    };
    if !metadata.is_dir() {
        return metadata.len();
    }
    let Ok(entries) = fs::read_dir(path) else {
        return 0;
    };
    entries.flatten().map(|entry| size_of(&entry.path())).sum()
}
