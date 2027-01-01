//! The only way a test starts a broker binary.
//!
//! A serving broker runs the janitor against its cache-manifest registry, and
//! without an override that is the user's own. Every command built here reads
//! a registry under the build directory that nothing creates.

#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::process::Command;

const REGISTRY_ENV: &str = "RUNNING_PROCESS_MANIFEST_DIR";

/// The registry test brokers read.
pub fn registry() -> PathBuf {
    Path::new(env!("CARGO_TARGET_TMPDIR")).join("isolated-broker-registry")
}

fn isolated(binary: &str) -> Command {
    let mut command = Command::new(binary);
    command.env(REGISTRY_ENV, registry());
    command
}

/// `running-process-broker-v2` with an isolated registry.
pub fn v2() -> Command {
    isolated(env!("CARGO_BIN_EXE_running-process-broker-v2"))
}

/// `running-process-broker-v1` with an isolated registry.
#[cfg(feature = "daemon")]
pub fn v1() -> Command {
    isolated(v1_binary_path())
}

/// For arguments that name the v1 binary. Start it with [`v1`].
#[cfg(feature = "daemon")]
pub fn v1_binary_path() -> &'static str {
    env!("CARGO_BIN_EXE_running-process-broker-v1")
}

#[test]
fn test_brokers_start_only_with_an_isolated_registry() {
    let command = v2();
    let configured = command
        .get_envs()
        .find_map(|(name, value)| (name == REGISTRY_ENV).then_some(value).flatten());
    assert_eq!(configured, Some(registry().as_os_str()));

    // Anything that reaches a broker binary without going through this file.
    let forbidden = [
        "CARGO_BIN_EXE_running-process-broker",
        "Command::new(v1_binary_path",
        "Command::new(crate::isolated_broker",
        "Command::new(isolated_broker",
    ];
    let tests = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests");
    let mut pending = vec![tests];
    let mut offenders = Vec::new();
    while let Some(dir) = pending.pop() {
        for entry in std::fs::read_dir(&dir).expect("read tests dir") {
            let path = entry.expect("tests dir entry").path();
            if path.is_dir() {
                pending.push(path);
            } else if path.extension().is_some_and(|e| e == "rs")
                && !path.ends_with("broker/isolated_broker.rs")
            {
                let source = std::fs::read_to_string(&path).expect("read test source");
                for needle in forbidden {
                    if source.contains(needle) {
                        offenders.push(format!("{}: {needle}", path.display()));
                    }
                }
            }
        }
    }
    assert!(
        offenders.is_empty(),
        "start broker binaries through tests/broker/isolated_broker.rs: {offenders:#?}"
    );
}
