//! The broker binaries run the janitor on their own. Every path lives in a
//! temp directory, including the registry the broker reads.

#![cfg(feature = "client")]

use std::fs::File;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant, SystemTime};

#[path = "broker/isolated_broker.rs"]
mod isolated_broker;

use running_process::daemon_registration::manifest;
use running_process::daemon_registration_compat::{
    CacheManifestBuilder, CacheRootKind, Lease, Retention,
};

const WEEK: Duration = Duration::from_secs(7 * 24 * 60 * 60);

struct Host {
    tmp: tempfile::TempDir,
    _live: Lease,
}

impl Host {
    /// Versions 0.9.0 (still running), 1.0.0 (retired), 2.0.0 (previous) and
    /// 3.0.0 (current), all last used a week ago. 1.0.0 also declares a
    /// shared and an unmarked root.
    fn new() -> Self {
        let tmp = tempfile::tempdir().unwrap();
        let state = tmp.path().join("state");
        let registry = tmp.path().join("registry");
        let mut leases = Vec::new();
        for version in ["0.9.0", "1.0.0", "2.0.0", "3.0.0"] {
            let lease_path = state.join(format!("{version}.lease"));
            std::fs::create_dir_all(state.join(version)).unwrap();
            std::fs::write(state.join(version).join("artifact"), b"data").unwrap();
            leases.push(Lease::acquire(&lease_path).unwrap());
            let mut builder = CacheManifestBuilder::new("zccache", version).retained_root(
                CacheRootKind::CacheData,
                state.join(version).to_str().unwrap(),
                Retention::per_version(lease_path, state.clone()),
            );
            if version == "1.0.0" {
                for name in ["shared", "unmarked"] {
                    std::fs::create_dir_all(tmp.path().join(name)).unwrap();
                }
                builder = builder
                    .retained_root(
                        CacheRootKind::CacheData,
                        tmp.path().join("shared").to_str().unwrap(),
                        Retention::Shared,
                    )
                    .root(
                        CacheRootKind::CacheData,
                        tmp.path().join("unmarked").to_str().unwrap(),
                    );
            }
            builder.publish_in(registry.clone()).unwrap();
        }
        let live = leases.remove(0);
        drop(leases);

        let week_ago = SystemTime::now() - WEEK;
        for entry in std::fs::read_dir(&state).unwrap().flatten() {
            if entry.path().extension().is_some_and(|e| e == "lease") {
                File::options()
                    .write(true)
                    .open(entry.path())
                    .unwrap()
                    .set_modified(week_ago)
                    .unwrap();
            }
        }
        for entry in std::fs::read_dir(&registry).unwrap().flatten() {
            let mut record = manifest::read_manifest(&entry.path()).unwrap();
            record.last_active_unix_ms -= u64::try_from(WEEK.as_millis()).unwrap();
            manifest::write_to_central_in_dir(
                &registry,
                &record.service_name,
                &record.service_version,
                &record,
            )
            .unwrap();
        }
        Self { tmp, _live: live }
    }

    fn path(&self, name: &str) -> PathBuf {
        self.tmp.path().join(name)
    }

    /// `command` with everything it could read or write under the temp dir.
    fn broker(&self, mut command: Command) -> Command {
        for (name, dir) in [
            ("HOME", "home"),
            ("XDG_DATA_HOME", "data"),
            // The temp dir itself: a deeper one overflows `sun_path`.
            ("XDG_RUNTIME_DIR", "."),
        ] {
            let dir = self.path(dir);
            running_process::broker::secure_dir::ensure_private_dir(&dir).unwrap();
            command.env(name, dir);
        }
        // Replaces the empty registry with this host's.
        command
            .env("RUNNING_PROCESS_MANIFEST_DIR", self.path("registry"))
            .env("RUNNING_PROCESS_BROKER_JANITOR_DELAY_SECS", "1")
            .env_remove("RUNNING_PROCESS_BROKER_JANITOR")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    fn assert_only_the_retired_version_expired(&self) {
        assert!(!self.path("state/1.0.0").exists(), "the retired version");
        for kept in [
            "state/0.9.0",
            "state/2.0.0",
            "state/3.0.0",
            "shared",
            "unmarked",
        ] {
            assert!(self.path(kept).exists(), "{kept} must survive");
        }
    }
}

/// Run `command` until `done` or `limit`, then kill it and return its stderr.
fn run_until(mut command: Command, limit: Duration, done: impl Fn() -> bool) -> String {
    let mut child: Child = command.spawn().unwrap();
    let deadline = Instant::now() + limit;
    while !done() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(50));
    }
    // The log line follows the deletion.
    std::thread::sleep(Duration::from_millis(500));
    let exited = child.try_wait().unwrap();
    let _ = child.kill();
    let output = child.wait_with_output().unwrap();
    let log = String::from_utf8_lossy(&output.stderr).into_owned();
    assert!(exited.is_none(), "the broker exited: {log}");
    log
}

fn v2(host: &Host) -> Command {
    let mut command = host.broker(isolated_broker::v2());
    command.args(["--program", "j"]);
    command
}

#[test]
fn a_running_v2_broker_expires_a_retired_version() {
    let host = Host::new();

    let log = run_until(v2(&host), Duration::from_secs(20), || {
        !host.path("registry/zccache-1.0.0.pb").exists()
    });

    host.assert_only_the_retired_version_expired();
    let lines: Vec<_> = log.lines().filter(|l| l.contains("janitor")).collect();
    assert_eq!(lines.len(), 1, "one line per pass: {log}");
    assert!(lines[0].contains("freed 4 bytes"), "{log}");
}

#[test]
fn the_janitor_can_be_turned_off() {
    let host = Host::new();
    let mut command = v2(&host);
    command.env("RUNNING_PROCESS_BROKER_JANITOR", "0");

    let log = run_until(command, Duration::from_secs(4), || false);

    assert!(host.path("state/1.0.0").exists());
    assert!(!log.contains("janitor"), "{log}");
}

#[cfg(all(unix, feature = "daemon"))]
#[test]
fn a_serving_v1_broker_expires_a_retired_version() {
    let host = Host::new();
    let mut command = host.broker(isolated_broker::v1());
    command
        .arg("--serve-launch")
        .arg(host.path("v1.sock"))
        .arg("--service-def-dir")
        .arg(host.path("services"));

    let log = run_until(command, Duration::from_secs(20), || {
        !host.path("registry/zccache-1.0.0.pb").exists()
    });

    host.assert_only_the_retired_version_expired();
    assert!(log.contains("janitor: freed 4 bytes"), "{log}");
}
