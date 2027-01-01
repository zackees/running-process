use std::collections::HashMap;
use std::path::{Path, PathBuf};

use crate::broker::protocol::CacheManifest;
use crate::cleanup::{now_unix_ms, CleanupAction, CleanupError};
use crate::daemon_registration::host_identity;
use crate::daemon_registration::reclaim::{per_version, stale_temp_manifests, Keep, Registry};

/// Prune selection options.
#[derive(Debug, Clone)]
pub struct PruneOptions {
    /// Only prune manifests inactive for at least this many seconds.
    pub dormant_after_secs: Option<u64>,
    /// Keep manifests with a current daemon.
    pub keep_current: bool,
    /// Keep the N most recently active manifests per service.
    pub keep_last: Option<usize>,
    /// Restrict to one service.
    pub service: Option<String>,
    /// Restrict to one version.
    pub version: Option<String>,
    /// Delete selected paths. False means dry-run.
    pub confirm: bool,
}

/// Select and optionally delete prunable roots.
///
/// A root is selected only when it is declared
/// [`Retention::PerVersion`](crate::daemon_registration::retention::Retention)
/// and its lease is free. Records from earlier boots of this machine count:
/// the lease, not the boot id, proves liveness. Without a service or version
/// filter, abandoned temporary manifests are removed too.
pub fn run(
    registry_dir: &Path,
    options: &PruneOptions,
) -> Result<Vec<CleanupAction>, CleanupError> {
    let mut registry = Registry::load(registry_dir);
    let keep_last = keep_last_keys(&registry.records, options.keep_last);
    let machine_id = host_identity::current().machine_id;
    let now_ms = now_unix_ms();
    let mut actions = Vec::new();

    for index in 0..registry.records.len() {
        let manifest = &registry.records[index];
        if manifest
            .host
            .as_ref()
            .is_some_and(|host| !host.machine_id.is_empty() && host.machine_id != machine_id)
        {
            continue;
        }
        if let Some(service) = &options.service {
            if &manifest.service_name != service {
                continue;
            }
        }
        if let Some(version) = &options.version {
            if &manifest.service_version != version {
                continue;
            }
        }
        let key = manifest_key(manifest);
        if keep_last.contains_key(&key) {
            continue;
        }
        if options.keep_current && manifest.current_daemon.is_some() {
            continue;
        }
        if let Some(dormant_after_secs) = options.dormant_after_secs {
            let dormant_ms = dormant_after_secs.saturating_mul(1000);
            if now_ms.saturating_sub(manifest.last_active_unix_ms) < dormant_ms {
                continue;
            }
        }

        let service_name = manifest.service_name.clone();
        let service_version = manifest.service_version.clone();
        let mut order: Vec<(usize, PathBuf)> = manifest
            .roots
            .iter()
            .map(|root| PathBuf::from(&root.path))
            .enumerate()
            .collect();
        // A root holding a lease goes last, so its siblings can still use it.
        let leases: Vec<PathBuf> = manifest
            .roots
            .iter()
            .filter_map(|root| per_version(root).ok().map(|(lease, _)| lease))
            .collect();
        order.sort_by_key(|(_, path)| leases.iter().any(|lease| lease.starts_with(path)));

        for (root, path) in order {
            let outcome = registry.reclaim(index, root, options.confirm);
            actions.push(action(
                &service_name,
                &service_version,
                path,
                "prune",
                options.confirm,
                outcome.err(),
            ));
        }
        // Do not keep an idle version's daemon from starting.
        registry.release_leases();
    }

    if options.service.is_none() && options.version.is_none() {
        for path in stale_temp_manifests(registry_dir) {
            let failed = if options.confirm {
                std::fs::remove_file(&path).err().map(Keep::Failed)
            } else {
                None
            };
            actions.push(action("", "", path, "stale-tmp", options.confirm, failed));
        }
    }

    Ok(actions)
}

fn action(
    service_name: &str,
    service_version: &str,
    path: PathBuf,
    what: &str,
    confirm: bool,
    kept: Option<Keep>,
) -> CleanupAction {
    let reason = match (&kept, confirm) {
        (Some(_), _) => what.to_string(),
        (None, true) => format!("{what}-confirmed"),
        (None, false) => format!("{what}-dry-run"),
    };
    CleanupAction {
        service_name: service_name.to_string(),
        service_version: service_version.to_string(),
        path,
        reason,
        deleted: confirm && kept.is_none(),
        skipped: kept.is_some(),
        skip_reason: kept.map(|keep| keep.to_string()),
    }
}

fn keep_last_keys(manifests: &[CacheManifest], keep_last: Option<usize>) -> HashMap<String, ()> {
    let Some(limit) = keep_last else {
        return HashMap::new();
    };
    let mut by_service: HashMap<&str, Vec<&CacheManifest>> = HashMap::new();
    for manifest in manifests {
        by_service
            .entry(&manifest.service_name)
            .or_default()
            .push(manifest);
    }
    let mut out = HashMap::new();
    for manifests in by_service.values_mut() {
        manifests.sort_by_key(|m| std::cmp::Reverse(m.last_active_unix_ms));
        for manifest in manifests.iter().take(limit) {
            out.insert(manifest_key(manifest), ());
        }
    }
    out
}

fn manifest_key(manifest: &CacheManifest) -> String {
    format!("{}@{}", manifest.service_name, manifest.service_version)
}
