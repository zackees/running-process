#![cfg(feature = "client")]

use running_process::broker::manifest;
use running_process::broker::protocol::{
    CacheManifest, CacheRoot, CacheRootKind, StorageDisposition,
};
use running_process::daemon_registration::retention::Retention;

/// Declare the manifest's first root per-version, with a free lease beside it.
pub fn declare_per_version(manifest: &mut CacheManifest) {
    let root = std::path::PathBuf::from(&manifest.roots[0].path);
    let lease = root.with_extension("lease");
    std::fs::write(&lease, b"").unwrap();
    Retention::per_version(lease, root.parent().unwrap()).declare(&mut manifest.roots[0]);
}

pub fn sample_manifest(
    service: &str,
    version: &str,
    root: &std::path::Path,
    kind: CacheRootKind,
    disposition: StorageDisposition,
) -> CacheManifest {
    CacheManifest {
        manifest_schema_version: 1,
        media_type: manifest::CACHE_MANIFEST_MEDIA_TYPE.to_string(),
        self_sha256: Vec::new(),
        host: Some(running_process::broker::host_identity::current()),
        current_operation: None,
        valid_until_unix_ms: 0,
        service_name: service.to_string(),
        service_version: version.to_string(),
        broker_envelope_version: "v1".to_string(),
        created_at_unix_ms: 1,
        last_active_unix_ms: 1,
        roots: vec![CacheRoot {
            path: root.to_string_lossy().into_owned(),
            kind: kind as i32,
            estimated_size_bytes: 1,
            disposition: disposition as i32,
            labels: Default::default(),
            quota: None,
            teardown_hook: None,
            exclude_globs: Vec::new(),
            platform_paths: Default::default(),
            ownership: None,
            endpoint: None,
        }],
        current_daemon: None,
        cleanup_policy: None,
        broker_instance: "shared".to_string(),
        depends_on: Vec::new(),
        provides: Vec::new(),
        observability: None,
        bundle_id: String::new(),
    }
}
