//! A sealed v1 manifest whose root carries several labels must still verify.
//! Protobuf map entries have no fixed order, so a reader cannot rely on
//! re-encoding the record to reproduce the sealed bytes.

#![cfg(feature = "daemon-registration")]

use running_process::daemon_registration::builders::CacheManifestBuilder;
use running_process::daemon_registration::manifest;
use running_process::daemon_registration::protocol::CacheRootKind;

#[test]
fn a_root_with_several_labels_reads_back_every_time() {
    let tmp = tempfile::tempdir().unwrap();
    let registry = tmp.path().join("registry");
    let mut record = CacheManifestBuilder::new("zccache", "1.0.0")
        .root(CacheRootKind::CacheData, "/cache")
        .build()
        .unwrap();
    for index in 0..8 {
        record.roots[0]
            .labels
            .insert(format!("key-{index}"), format!("value-{index}"));
    }
    let path = manifest::write_to_central_in_dir(&registry, "zccache", "1.0.0", &record).unwrap();

    let failed = (0..32)
        .filter(|_| manifest::read_manifest(&path).is_err())
        .count();

    assert_eq!(failed, 0, "{failed} of 32 reads failed to verify");
}

#[test]
fn a_changed_byte_is_still_rejected() {
    let tmp = tempfile::tempdir().unwrap();
    let registry = tmp.path().join("registry");
    let mut record = CacheManifestBuilder::new("zccache", "1.0.0")
        .root(CacheRootKind::CacheData, "/cache")
        .build()
        .unwrap();
    for key in ["a", "b", "c"] {
        record.roots[0]
            .labels
            .insert(key.to_string(), "value".to_string());
    }
    let path = manifest::write_to_central_in_dir(&registry, "zccache", "1.0.0", &record).unwrap();
    let mut bytes = std::fs::read(&path).unwrap();
    let at = bytes
        .windows(6)
        .position(|window| window == b"/cache")
        .unwrap();
    bytes[at + 1] = b'C';
    std::fs::write(&path, bytes).unwrap();

    for _ in 0..32 {
        assert!(manifest::read_manifest(&path).is_err());
    }
}
