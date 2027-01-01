//! The declaration and lease an application hands to cleanup.

#![cfg(feature = "daemon-registration")]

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
