//! The declaration and lease an application hands to cleanup.

#![cfg(feature = "daemon-registration")]

use std::process::Command;
use std::time::{Duration, Instant};

use running_process::daemon_registration_compat::{
    CacheManifest, CacheManifestBuilder, CacheRootKind, Lease, Retention,
};

#[test]
fn a_round_trip_preserves_scope_and_lease() {
    let tmp = tempfile::tempdir().unwrap();
    let per_version = Retention::per_version(tmp.path().join("v1.lease"), tmp.path());
    let path = CacheManifestBuilder::new("zccache", "1.0.0")
        .root(CacheRootKind::CacheLogs, "/unclassified")
        .retained_root(CacheRootKind::CacheData, "/v1", per_version.clone())
        .retained_root(CacheRootKind::CacheIndex, "/shared", Retention::Shared)
        .publish_in(tmp.path().join("registry"))
        .unwrap();

    let manifest = CacheManifest::read(path).unwrap();

    assert_eq!(
        manifest.root_retentions().collect::<Vec<_>>(),
        [None, Some(per_version), Some(Retention::Shared)]
    );
}

/// Set on the copy of this test binary that only holds a lease.
const HOLD_LEASE_ENV: &str = "RUNNING_PROCESS_TEST_HOLD_LEASE";

#[test]
fn killing_the_holder_frees_the_lease() {
    if let Some(path) = std::env::var_os(HOLD_LEASE_ENV) {
        let path = std::path::PathBuf::from(path);
        let _lease = Lease::acquire(&path).unwrap();
        std::fs::write(path.with_extension("ready"), b"").unwrap();
        std::thread::sleep(Duration::from_secs(60));
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("daemon.lease");
    let mut holder = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "killing_the_holder_frees_the_lease"])
        .env(HOLD_LEASE_ENV, &path)
        .spawn()
        .unwrap();
    let started = Instant::now();
    while !path.with_extension("ready").exists() {
        assert!(
            started.elapsed() < Duration::from_secs(30),
            "the holder never took the lease"
        );
        std::thread::sleep(Duration::from_millis(20));
    }

    let while_alive = Lease::acquire(&path).map(drop);
    // `kill` is SIGKILL / TerminateProcess: no destructor runs in the holder.
    holder.kill().unwrap();
    holder.wait().unwrap();

    assert_eq!(
        while_alive.unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    Lease::acquire(&path).unwrap();
}

#[test]
fn the_lease_is_exclusive_until_dropped() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("state").join("daemon.lease");

    let held = Lease::acquire(&path).unwrap();
    let refused = Lease::acquire(&path).unwrap_err();
    assert_eq!(refused.kind(), std::io::ErrorKind::WouldBlock);

    drop(held);
    Lease::acquire(&path).unwrap();
}
