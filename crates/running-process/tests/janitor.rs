//! The janitor, driven the way an external broker drives it. Every path here
//! lives in a temp directory.

#![cfg(feature = "daemon-registration")]

use std::fs::File;
use std::path::PathBuf;
use std::time::{Duration, SystemTime};

use running_process::daemon_registration::manifest;
use running_process::daemon_registration_compat::{
    run_janitor, CacheManifestBuilder, CacheRootKind, JanitorOptions, JanitorReport, Lease,
    Retention,
};

const WEEK: Duration = Duration::from_secs(7 * 24 * 60 * 60);

struct Host {
    tmp: tempfile::TempDir,
}

impl Host {
    fn new() -> Self {
        let tmp = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(tmp.path().join("state")).unwrap();
        Self { tmp }
    }

    fn registry(&self) -> PathBuf {
        self.tmp.path().join("registry")
    }

    fn state(&self) -> PathBuf {
        self.tmp.path().join("state")
    }

    fn root(&self, version: &str) -> PathBuf {
        self.state().join(version)
    }

    fn lease(&self, version: &str) -> PathBuf {
        self.state().join(format!("{version}.lease"))
    }

    fn record(&self, version: &str) -> PathBuf {
        self.registry().join(format!("zccache-{version}.pb"))
    }

    fn manifest(&self, version: &str) -> CacheManifestBuilder {
        CacheManifestBuilder::new("zccache", version).retained_root(
            CacheRootKind::CacheData,
            self.root(version).to_str().unwrap(),
            Retention::per_version(self.lease(version), self.state()),
        )
    }

    /// Start a daemon: take the lease, create the root, publish.
    fn start(&self, version: &str) -> Lease {
        let lease = Lease::acquire(self.lease(version)).unwrap();
        std::fs::create_dir_all(self.root(version)).unwrap();
        std::fs::write(self.root(version).join("artifact"), b"data").unwrap();
        self.manifest(version).publish_in(self.registry()).unwrap();
        lease
    }

    /// Start and stop one daemon per version.
    fn ran(versions: &[&str]) -> Self {
        let host = Self::new();
        for version in versions {
            drop(host.start(version));
        }
        host
    }

    /// Run a default pass as if every version was last used a week ago.
    fn pass_after_grace(&self) -> JanitorReport {
        self.age_everything();
        self.pass(JanitorOptions::default())
    }

    /// Push every lease and record a week into the past.
    fn age_everything(&self) {
        let week_ago = SystemTime::now() - WEEK;
        for entry in std::fs::read_dir(self.state()).unwrap().flatten() {
            let path = entry.path();
            if path.extension().is_some_and(|e| e == "lease") {
                // A held lease is locked, but its timestamp can still be set.
                File::options()
                    .write(true)
                    .open(path)
                    .unwrap()
                    .set_modified(week_ago)
                    .unwrap();
            }
        }
        for entry in std::fs::read_dir(self.registry()).unwrap().flatten() {
            let mut record = manifest::read_manifest(&entry.path()).unwrap();
            record.last_active_unix_ms -= u64::try_from(WEEK.as_millis()).unwrap();
            manifest::write_to_central_in_dir(
                &self.registry(),
                &record.service_name,
                &record.service_version,
                &record,
            )
            .unwrap();
        }
    }

    fn pass(&self, options: JanitorOptions) -> JanitorReport {
        run_janitor(Some(&self.registry()), &options).unwrap()
    }
}

#[test]
fn a_superseded_version_expires_after_the_grace_period() {
    let host = Host::ran(&["1.0.0", "2.0.0"]);
    host.age_everything();

    let report = host.pass(JanitorOptions {
        keep_previous: 0,
        ..JanitorOptions::default()
    });

    assert!(!host.root("1.0.0").exists());
    assert!(!host.record("1.0.0").exists());
    assert!(host.root("2.0.0").exists());
    assert!(host.record("2.0.0").exists());
    assert_eq!(report.freed_bytes, 4);
    assert_eq!(report.removed_records, 1);
    assert_eq!(
        report.to_string(),
        "janitor: freed 4 bytes (1 roots, 1 records); skipped current=4"
    );
}

#[test]
fn one_previous_version_is_kept_by_default() {
    let host = Host::ran(&["1.0.0", "2.0.0", "10.0.0"]);

    host.pass_after_grace();

    assert!(!host.root("1.0.0").exists());
    assert!(host.root("2.0.0").exists(), "the rollback version");
    assert!(host.root("10.0.0").exists());
}

#[test]
fn a_running_version_is_kept_and_its_grace_restarts() {
    let host = Host::new();
    let running = host.start("1.0.0");
    drop(host.start("2.0.0"));
    drop(host.start("3.0.0"));

    let report = host.pass_after_grace();
    assert!(host.root("1.0.0").exists());
    assert_eq!(report.skipped_bytes["lease-held"], 4);
    // Stamped by the pass, so a daemon that is later killed still gets its grace.
    let stamped = std::fs::metadata(host.lease("1.0.0"))
        .unwrap()
        .modified()
        .unwrap();
    assert!(stamped.elapsed().unwrap() < Duration::from_secs(60));

    drop(running);
    // Release stamps the lease, so the week of idling has not happened yet.
    let report = host.pass(JanitorOptions::default());
    assert!(host.root("1.0.0").exists());
    assert_eq!(report.skipped_bytes["grace"], 4);
}

#[test]
fn a_short_grace_is_raised_to_the_floor() {
    let host = Host::ran(&["1.0.0", "2.0.0", "3.0.0"]);

    host.pass(JanitorOptions {
        grace: Duration::ZERO,
        keep_previous: 0,
    });

    assert!(host.root("1.0.0").exists());
    assert!(host.root("2.0.0").exists());
}

#[test]
fn shared_and_unmarked_roots_survive() {
    let host = Host::new();
    let shared = host.state().join("packages");
    let unmarked = host.state().join("logs-1.0.0");
    std::fs::create_dir_all(&shared).unwrap();
    std::fs::create_dir_all(&unmarked).unwrap();
    for version in ["1.0.0", "2.0.0", "3.0.0"] {
        drop(host.start(version));
    }
    host.manifest("1.0.0")
        .retained_root(
            CacheRootKind::CacheData,
            shared.to_str().unwrap(),
            Retention::Shared,
        )
        .root(CacheRootKind::CacheLogs, unmarked.to_str().unwrap())
        .publish_in(host.registry())
        .unwrap();

    host.pass_after_grace();

    assert!(!host.root("1.0.0").exists());
    assert!(shared.exists());
    assert!(unmarked.exists());
    assert!(
        host.record("1.0.0").exists(),
        "the record still accounts for the unmarked root"
    );
}

#[test]
fn a_pass_killed_after_the_rename_is_finished_by_the_next() {
    let host = Host::ran(&["1.0.0", "2.0.0", "3.0.0"]);
    let aside = host.state().join(".1.0.0.rp-retired");
    std::fs::rename(host.root("1.0.0"), &aside).unwrap();

    host.pass_after_grace();

    assert!(!aside.exists());
    assert!(!host.record("1.0.0").exists());
}

#[test]
fn a_pass_killed_before_removing_the_record_is_finished_by_the_next() {
    let host = Host::ran(&["1.0.0", "2.0.0", "3.0.0"]);
    std::fs::remove_dir_all(host.root("1.0.0")).unwrap();

    let report = host.pass_after_grace();

    assert!(!host.record("1.0.0").exists());
    assert_eq!(report.removed_records, 1);
    assert!(host.root("2.0.0").exists());
}

#[test]
fn a_record_whose_state_root_is_unavailable_is_kept() {
    let host = Host::ran(&["1.0.0", "2.0.0", "3.0.0"]);
    host.age_everything();
    std::fs::rename(host.state(), host.tmp.path().join("unmounted")).unwrap();

    let report = host.pass(JanitorOptions::default());

    assert_eq!(report.removed_records, 0);
    assert!(host.record("1.0.0").exists());
}

#[test]
fn a_lease_inside_the_root_does_not_block_expiry() {
    let host = Host::new();
    for version in ["1.0.0", "2.0.0", "3.0.0"] {
        let root = host.root(version);
        let lease = Lease::acquire(root.join("writer.lock")).unwrap();
        CacheManifestBuilder::new("zccache", version)
            .retained_root(
                CacheRootKind::CacheData,
                root.to_str().unwrap(),
                Retention::per_version(root.join("writer.lock"), host.state()),
            )
            .publish_in(host.registry())
            .unwrap();
        drop(lease);
    }
    // No leases beside the roots, so only the records need ageing.
    for version in ["1.0.0", "2.0.0", "3.0.0"] {
        File::options()
            .write(true)
            .open(host.root(version).join("writer.lock"))
            .unwrap()
            .set_modified(SystemTime::now() - WEEK)
            .unwrap();
    }

    host.pass_after_grace();

    assert!(!host.root("1.0.0").exists());
    assert!(!host.record("1.0.0").exists());
    assert!(host.root("2.0.0").exists());
}

#[test]
fn prereleases_of_one_version_do_not_retire_each_other() {
    let host = Host::ran(&["1.0.0-alpha", "1.0.0-beta", "1.0.0-rc"]);

    host.pass_after_grace();

    assert!(host.root("1.0.0-alpha").exists());
}

#[test]
fn a_newer_version_under_another_state_root_retires_nothing() {
    let host = Host::ran(&["1.0.0"]);
    let elsewhere = host.tmp.path().join("elsewhere");
    for version in ["2.0.0", "3.0.0"] {
        let root = elsewhere.join(version);
        std::fs::create_dir_all(&root).unwrap();
        CacheManifestBuilder::new("zccache", version)
            .retained_root(
                CacheRootKind::CacheData,
                root.to_str().unwrap(),
                Retention::per_version(elsewhere.join("lease"), &elsewhere),
            )
            .publish_in(host.registry())
            .unwrap();
    }

    host.pass_after_grace();

    assert!(host.root("1.0.0").exists());
}
