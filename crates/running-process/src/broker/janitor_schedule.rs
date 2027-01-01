//! Runs the [janitor](crate::daemon_registration::janitor) from this
//! repository's broker binaries.
//!
//! Passes run on their own thread, which holds no broker lock and is never
//! joined: a slow or stuck filesystem cannot delay a request or shutdown
//! (#1392). A process that exits mid-pass leaves state that a later pass
//! finishes.

use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::Duration;

use crate::daemon_registration::janitor::{self, JanitorOptions, MIN_GRACE};
use crate::daemon_registration::manifest;
use crate::platform::resources::{disk_capacity, DiskCapacity};

/// Delay before the first pass. Short-lived brokers never run one.
const FIRST_PASS_DELAY_SECS: usize = 5 * 60;
const PASS_INTERVAL: Duration = Duration::from_secs(4 * 60 * 60);

/// Start the background passes unless `RUNNING_PROCESS_BROKER_JANITOR` is
/// falsy. `program` prefixes the one log line each pass writes to stderr.
pub fn start(program: &'static str) {
    if !crate::env_vars::BROKER_JANITOR.is_set() {
        return;
    }
    let delay = crate::env_vars::BROKER_JANITOR_DELAY_SECS.count_or(FIRST_PASS_DELAY_SECS);
    let registry = manifest::central_registry_dir();
    let spawned = thread::Builder::new()
        .name("broker-janitor".to_owned())
        .spawn(move || {
            thread::sleep(Duration::from_secs(delay as u64));
            loop {
                let line = pass(&registry);
                // A diagnostic that cannot be delivered is not a broker fault.
                let _ = writeln!(std::io::stderr(), "{program}: {line}");
                thread::sleep(PASS_INTERVAL);
            }
        });
    if let Err(err) = spawned {
        let _ = writeln!(std::io::stderr(), "{program}: janitor not started: {err}");
    }
}

fn pass(registry: &Path) -> String {
    let grace = grace_for(tightest(registry));
    let options = JanitorOptions {
        grace,
        ..JanitorOptions::default()
    };
    let hours = grace.as_secs() / 3600;
    match janitor::run(registry, &options) {
        Ok(report) => format!("{report}; grace {hours}h"),
        Err(err) => format!("janitor: pass failed: {err}"),
    }
}

/// The fullest of the filesystems that hold the registry and the declared
/// state roots. `None` when none of them can be measured.
fn tightest(registry: &Path) -> Option<DiskCapacity> {
    let mut paths: Vec<PathBuf> = janitor::state_roots(registry);
    paths.push(registry.to_path_buf());
    paths
        .iter()
        .filter_map(|path| disk_capacity(path).ok())
        .filter(|disk| disk.total > 0)
        .min_by_key(free_percent)
}

fn free_percent(disk: &DiskCapacity) -> u64 {
    (u128::from(disk.available) * 100 / u128::from(disk.total.max(1))) as u64
}

/// Grace period for the free space on `disk`. An unmeasured disk keeps the
/// default: in doubt, keep.
fn grace_for(disk: Option<DiskCapacity>) -> Duration {
    const HOUR: u64 = 60 * 60;
    let default = JanitorOptions::default().grace;
    let Some(disk) = disk else { return default };
    match free_percent(&disk) {
        20.. => default,
        10..=19 => Duration::from_secs(24 * HOUR),
        5..=9 => Duration::from_secs(6 * HOUR),
        _ => MIN_GRACE,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn grace_shortens_with_free_space_and_never_below_the_floor() {
        let hours = |available| {
            let disk = DiskCapacity {
                total: 100,
                available,
            };
            grace_for(Some(disk)).as_secs() / 3600
        };
        assert_eq!(
            [100, 20, 19, 10, 9, 5, 4, 0].map(hours),
            [72, 72, 24, 24, 6, 6, 1, 1]
        );
        assert_eq!(grace_for(None), JanitorOptions::default().grace);
        assert!(hours(0) * 3600 >= MIN_GRACE.as_secs());
    }
}
