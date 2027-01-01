//! `cleanup prune` only deletes a root that was declared per-version and whose
//! lease is free. Every path here lives in a temp directory.

#![cfg(feature = "client")]

use std::fs::File;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

use running_process::broker::manifest;
use running_process::broker::protocol::{CacheManifest, CacheRootKind, StorageDisposition};
use running_process::cleanup::prune::{self, PruneOptions};

use super::common::sample_manifest;

struct Host {
    _tmp: tempfile::TempDir,
    registry: PathBuf,
    state: PathBuf,
}

impl Host {
    fn new() -> Self {
        let tmp = tempfile::tempdir().unwrap();
        let registry = tmp.path().join("registry");
        let state = tmp.path().join("state");
        std::fs::create_dir_all(&state).unwrap();
        manifest::ensure_central_registry_dir(&registry).unwrap();
        Self {
            registry,
            state,
            _tmp: tmp,
        }
    }

    /// A version directory plus its lease file, kept outside the directory.
    fn version(&self, version: &str) -> (PathBuf, PathBuf) {
        let root = self.state.join(version);
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(root.join("artifact"), b"data").unwrap();
        let lease = self.state.join(format!("{version}.lease"));
        File::create(&lease).unwrap();
        (root, lease)
    }

    fn record(&self, version: &str, root: &Path, lease: &Path) -> CacheManifest {
        let mut record = sample_manifest(
            "zccache",
            version,
            root,
            CacheRootKind::CacheData,
            StorageDisposition::PruneWhenDormant,
        );
        record.roots[0].labels.insert(
            "running-process.retention".to_string(),
            format!(
                "v1\nper-version\n{}\n{}",
                lease.display(),
                self.state.display()
            ),
        );
        record
    }

    fn publish(&self, record: &CacheManifest) {
        manifest::write_to_central_in_dir(
            &self.registry,
            &record.service_name,
            &record.service_version,
            record,
        )
        .unwrap();
    }

    fn prune(&self) {
        prune::run(
            &self.registry,
            &PruneOptions {
                dormant_after_secs: None,
                keep_current: false,
                keep_last: None,
                service: None,
                version: None,
                confirm: true,
            },
        )
        .unwrap();
    }
}

#[test]
fn held_lease_survives_confirm() {
    let host = Host::new();
    let (root, lease) = host.version("1.0.0");
    host.publish(&host.record("1.0.0", &root, &lease));
    let holder = File::options().read(true).write(true).open(&lease).unwrap();
    holder.try_lock().unwrap();

    host.prune();

    assert!(root.join("artifact").exists(), "a live root was deleted");
}

#[test]
fn free_root_from_an_earlier_boot_is_selected() {
    let host = Host::new();
    let (root, lease) = host.version("1.0.0");
    let mut record = host.record("1.0.0", &root, &lease);
    record.host.as_mut().unwrap().boot_id = "an-earlier-boot".to_string();
    host.publish(&record);

    host.prune();

    assert!(!root.exists());
}

#[test]
fn unclassified_root_is_never_selected() {
    let host = Host::new();
    let (root, _) = host.version("1.0.0");
    host.publish(&sample_manifest(
        "zccache",
        "1.0.0",
        &root,
        CacheRootKind::CacheLocks,
        StorageDisposition::PruneOnUninstall,
    ));

    host.prune();

    assert!(root.join("artifact").exists());
}

#[test]
fn per_version_root_containing_another_records_root_is_kept() {
    let host = Host::new();
    let (root, lease) = host.version("1.0.0");
    let store = root.join("store");
    std::fs::create_dir_all(&store).unwrap();
    host.publish(&host.record("1.0.0", &root, &lease));
    host.publish(&sample_manifest(
        "zccache",
        "2.0.0",
        &store,
        CacheRootKind::CacheData,
        StorageDisposition::NeverPrune,
    ));

    host.prune();

    assert!(store.exists());
}

#[test]
fn root_outside_its_state_root_is_kept() {
    let host = Host::new();
    let (_, lease) = host.version("1.0.0");
    let outside = host.registry.parent().unwrap().join("outside");
    std::fs::create_dir_all(&outside).unwrap();
    host.publish(&host.record("1.0.0", &outside, &lease));

    host.prune();

    assert!(outside.exists());
}

#[test]
fn stale_tmp_manifests_are_removed_and_fresh_ones_kept() {
    let host = Host::new();
    let stale = host.registry.join(".zccache-1.0.0.pb.tmp-1-1");
    let fresh = host.registry.join(".zccache-1.0.0.pb.tmp-1-2");
    std::fs::write(&stale, b"partial").unwrap();
    std::fs::write(&fresh, b"partial").unwrap();
    let old = SystemTime::now() - Duration::from_secs(7 * 24 * 60 * 60);
    File::options()
        .write(true)
        .open(&stale)
        .unwrap()
        .set_modified(old)
        .unwrap();

    host.prune();

    assert!(!stale.exists());
    assert!(fresh.exists());
}

#[test]
fn a_prune_stopped_after_the_rename_is_finished() {
    let host = Host::new();
    let (root, lease) = host.version("1.0.0");
    host.publish(&host.record("1.0.0", &root, &lease));
    let aside = host.state.join(".1.0.0.rp-retired");
    std::fs::rename(&root, &aside).unwrap();

    host.prune();

    assert!(!aside.exists());
}

#[test]
fn a_root_whose_lease_file_is_missing_is_kept() {
    let host = Host::new();
    let (root, lease) = host.version("1.0.0");
    host.publish(&host.record("1.0.0", &root, &lease));
    std::fs::remove_file(&lease).unwrap();

    host.prune();

    assert!(root.exists());
}

#[test]
fn a_lease_inside_the_root_does_not_block_removal() {
    let host = Host::new();
    let (root, _) = host.version("1.0.0");
    let lease = root.join("writer.lock");
    File::create(&lease).unwrap();
    host.publish(&host.record("1.0.0", &root, &lease));

    host.prune();

    assert!(!root.exists());
}

#[cfg(unix)]
#[test]
fn a_symlinked_root_is_kept() {
    let host = Host::new();
    let (target, _) = host.version("2.0.0");
    let (root, lease) = host.version("1.0.0");
    std::fs::remove_dir_all(&root).unwrap();
    std::os::unix::fs::symlink(&target, &root).unwrap();
    host.publish(&host.record("1.0.0", &root, &lease));

    host.prune();

    assert!(target.join("artifact").exists());
}
