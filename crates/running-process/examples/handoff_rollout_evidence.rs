//! Production-rollout latency evidence for the handle-passing handoff
//! (#387).
//!
//! Unlike the in-process `handoff_serve_latency` benchmark (which runs
//! both the serve loop and the client inside one test binary), this
//! driver deploys the production topology as REAL separate OS processes:
//!
//! - a **server process** (this example re-invoked in `server` role) that
//!   runs the production [`serve_registered_backend`] accept loop — the
//!   same function `running-process-broker-v1 --serve` invokes — plus the
//!   backend side of the deployment: the startup endpoint-identity probe
//!   and either the production offer/ACK handoff wire exchange
//!   (`backend_lib::wire`) or the `backend_pipe` reconnect listener;
//! - a **client process** (this example in `driver` role) using the
//!   public `connect_to_backend` opt-in
//!   (`ConnectBackendRequest::adopt_handed_off_connection`).
//!
//! Broker and backend are co-located in the server process by
//! architectural necessity, not convenience: `serve_registered_backend`
//! verifies the startup endpoint probe against the serving process's OWN
//! identity (pid / exe_path / exe_hash), so the registered-backend
//! serve mode only supports a backend that embeds the serve loop. A
//! standalone broker binary fronting a separate backend process would
//! fail startup verification with `IdentityMismatch { field: "pid" }`.
//!
//! Two deployments are measured with the `handoff_latency_e2e`
//! methodology (`collect_latency_samples`: 5 warmup + 50 measured
//! iterations, monotonic `Instant` timing, nearest-rank P50/P99 via
//! `summarize_latency_samples`):
//!
//! - **handoff**: server configured `with_handoff_endpoint`; every client
//!   connect performs the full Hello, the server executes the platform
//!   transfer (`DuplicateHandle` on Windows, `sendmsg(SCM_RIGHTS)` on
//!   Unix), the backend side ACKs, the broker relays handoff-ready, and
//!   the client adopts the connection that carried Hello
//!   (`BackendConnectionRoute::HandlePassed`).
//! - **reconnect**: same server without a handoff endpoint (the
//!   production default); the client reconnects through the negotiated
//!   `backend_pipe` (`BackendConnectionRoute::BrokerNegotiated`).
//!
//! Every timed sample crosses a real process boundary and ends with one
//! probe/reply byte round trip on the resulting backend connection, so
//! each sample proves the route serves traffic. Measured numbers are
//! recorded in `docs/v1-handoff-optimization.md`.
//!
//! Usage:
//!
//! ```text
//! handoff_rollout_evidence driver
//! ```
//!
//! This is a dev-only evidence harness, not shipped tooling; the
//! `server` role is an internal re-invocation detail.

use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::thread;
use std::time::{Duration, Instant};

use interprocess::local_socket::prelude::*;
use interprocess::local_socket::ListenerOptions;
use prost::Message;
use running_process::broker::backend_handle::DaemonProcess;
use running_process::broker::backend_lib::wire::{read_handoff_offer, respond_to_handoff_offer};
use running_process::broker::backend_lifecycle::probe::{
    handle_endpoint_probe, DEFAULT_ENDPOINT_PROBE_TIMEOUT,
};
use running_process::broker::client::{
    connect_to_backend, BackendConnection, BackendConnectionRoute, ConnectBackendRequest,
};
use running_process::broker::protocol::{
    BrokerIsolation, Endpoint, HandoffOffer, ServiceDefinition,
};
use running_process::broker::secure_dir::ensure_private_dir;
use running_process::broker::server::handoff::{
    collect_latency_samples, summarize_latency_samples, HandoffLatencySummary,
};
use running_process::broker::server::{
    ensure_service_definition_dir, local_socket_name, serve_registered_backend,
    service_definition_path, BrokerInstanceKey, BrokerServeConfig, HandoffToken, HandoffTokenStore,
    HANDOFF_TOKEN_BYTES,
};
use running_process_platform_internal::platform::ipc::{
    endpoint_is_filesystem_backed, legacy_receive_handoff,
};

const SERVICE_NAME: &str = "zccache";
const SERVICE_VERSION: &str = "1.11.20";
const CLIENT_PROBE: u8 = 0xC3;
const BACKEND_REPLY: u8 = 0x5A;
const WARMUP_ITERATIONS: usize = 5;
const MEASURED_ITERATIONS: usize = 50;
const TOTAL_CONNECTIONS: usize = WARMUP_ITERATIONS + MEASURED_ITERATIONS;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("driver") => run_driver(),
        Some("server") => run_server(&args[1..]),
        _ => {
            eprintln!("usage: handoff_rollout_evidence driver");
            std::process::exit(2);
        }
    }
}

// ---------------------------------------------------------------------------
// Driver role: deploy the server process, measure both routes as a real
// out-of-process client.
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Handoff,
    Reconnect,
}

fn run_driver() {
    let handoff = measure_deployment(Mode::Handoff);
    let reconnect = measure_deployment(Mode::Reconnect);
    println!(
        "rollout-evidence[{os}]: handoff p50={}us p99={}us (n={}) \
         reconnect p50={}us p99={}us (n={})",
        handoff.p50.as_micros(),
        handoff.p99.as_micros(),
        handoff.sample_count,
        reconnect.p50.as_micros(),
        reconnect.p99.as_micros(),
        reconnect.sample_count,
        os = std::env::consts::OS,
    );
}

/// Deploy one real server process and measure the client-visible connect
/// latency of the requested route from this (separate) client process.
fn measure_deployment(mode: Mode) -> HandoffLatencySummary {
    let tmp = tempfile::tempdir().expect("temp dir for deployment");
    // The broker listener requires its immediate parent to be owner-private.
    // `tempfile` deliberately follows the process umask, so harden this
    // evidence deployment root explicitly before deriving Unix endpoints.
    ensure_private_dir(tmp.path()).expect("private deployment temp dir");
    let services = tmp.path().join("services");
    write_service_definition(&services);

    let label = match mode {
        Mode::Handoff => "387ho",
        Mode::Reconnect => "387rc",
    };
    let broker_socket = unique_socket_name(tmp.path(), &format!("{label}-brk"));
    let backend_endpoint = unique_socket_name(tmp.path(), &format!("{label}-be"));
    let handoff_endpoint = unique_socket_name(tmp.path(), &format!("{label}-hoff"));
    let ready_file = tmp.path().join("server-ready");

    let self_exe = std::env::current_exe().expect("driver binary path");
    let mut server_cmd = Command::new(&self_exe);
    server_cmd.arg("server");
    match mode {
        Mode::Handoff => server_cmd
            .arg("handoff")
            .arg(&broker_socket)
            .arg(&backend_endpoint)
            .arg(&handoff_endpoint),
        Mode::Reconnect => server_cmd
            .arg("reconnect")
            .arg(&broker_socket)
            .arg(&backend_endpoint),
    };
    server_cmd
        .arg(&ready_file)
        .arg(&services)
        .env("RUNNING_PROCESS_DAEMON_SCOPE", "dev");
    let mut server = ChildGuard::spawn(server_cmd, "server");
    wait_for_file_from(&ready_file, Duration::from_secs(15), &mut server);
    if mode == Mode::Reconnect {
        // Wait until the server has reclaimed the backend endpoint from
        // the startup-probe listener; otherwise an early client reconnect
        // would dial an unbound endpoint and burn a broker serve slot.
        wait_for_file_from(
            &serving_marker(&ready_file),
            Duration::from_secs(15),
            &mut server,
        );
    }

    let samples = collect_latency_samples(WARMUP_ITERATIONS, MEASURED_ITERATIONS, || {
        // Timed region: the full client-visible connect through the real
        // server process (Hello, then platform handoff + handoff-ready
        // relay + adoption, or backend_pipe reconnect) plus one
        // probe/reply round trip proving the route serves traffic.
        let started = Instant::now();
        let mut connection = connect_with_retry(&broker_socket, mode == Mode::Handoff);
        let reply = probe_roundtrip(&mut connection);
        let elapsed = started.elapsed();
        let expected_route = match mode {
            Mode::Handoff => BackendConnectionRoute::HandlePassed,
            Mode::Reconnect => BackendConnectionRoute::BrokerNegotiated,
        };
        assert_eq!(connection.route, expected_route, "unexpected route");
        assert_eq!(reply, BACKEND_REPLY, "backend must answer the probe");
        drop(connection);
        elapsed
    });

    server.wait_success();
    summarize(&samples, label)
}

/// One probe byte out, one reply byte back, on the backend connection.
fn probe_roundtrip(connection: &mut BackendConnection) -> u8 {
    connection
        .stream
        .write_all(&[CLIENT_PROBE])
        .expect("probe write");
    let mut reply = [0_u8; 1];
    connection
        .stream
        .read_exact(&mut reply)
        .expect("reply read");
    reply[0]
}

/// Client connect through the server process, retrying only while the
/// broker socket is not yet bound. Each successful dial performs one full
/// Hello negotiation against the real serve loop.
fn connect_with_retry(broker_endpoint: &str, adopt: bool) -> BackendConnection {
    let deadline = Instant::now() + allow_for_instrumentation(Duration::from_secs(30));
    loop {
        let mut request = ConnectBackendRequest::new(
            broker_endpoint,
            SERVICE_NAME,
            SERVICE_VERSION,
            SERVICE_VERSION,
        );
        request.adopt_handed_off_connection = adopt;
        request.handoff_ready_timeout = allow_for_instrumentation(Duration::from_secs(10));
        match connect_to_backend(request) {
            Ok(connection) => return connection,
            Err(err) => {
                assert!(
                    Instant::now() < deadline,
                    "timed out connecting through broker {broker_endpoint}: {err}"
                );
                thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

fn summarize(samples: &[Duration], label: &str) -> HandoffLatencySummary {
    assert_eq!(
        samples.len(),
        MEASURED_ITERATIONS,
        "{label} must collect every measured iteration"
    );
    assert!(
        samples.iter().all(|sample| *sample > Duration::ZERO),
        "{label} samples must be non-zero monotonic-clock durations"
    );
    let summary = summarize_latency_samples(samples).expect("non-empty sample set");
    assert!(
        summary.p50 <= summary.p99,
        "{label} P50 must not exceed P99"
    );
    summary
}

fn write_service_definition(root: &Path) {
    let exe = std::env::current_exe().expect("server binary path");
    let dir = exe.parent().expect("server binary dir").to_path_buf();
    let definition = ServiceDefinition {
        service_name: SERVICE_NAME.into(),
        binary_path: exe.to_string_lossy().into_owned(),
        isolation: BrokerIsolation::SharedBroker as i32,
        explicit_instance: String::new(),
        per_version_binary_dir: dir.to_string_lossy().into_owned(),
        min_version: "1.10.0".into(),
        version_allow_list: vec![SERVICE_VERSION.into()],
        labels: Default::default(),
    };
    ensure_service_definition_dir(root).expect("service definition dir");
    let path = service_definition_path(root, SERVICE_NAME).expect("service definition path");
    std::fs::write(path, definition.encode_to_vec()).expect("write service definition");
}

fn serving_marker(ready_file: &Path) -> PathBuf {
    let mut marker = ready_file.as_os_str().to_owned();
    marker.push(".serving");
    PathBuf::from(marker)
}

/// Stretch a deadline when the build is instrumented for coverage.
///
/// Every deadline in this harness was chosen against an ordinary debug build.
/// Under `-C instrument-coverage` the same work takes several times longer --
/// every function entry writes a counter, and the server this waits on is
/// itself instrumented -- so those deadlines stop describing "something is
/// wrong" and start describing "the machine is busy". That produced a ~10%
/// failure rate on the Coverage job, on `main` as often as on branches (#1114).
///
/// `LLVM_PROFILE_FILE` is how cargo-llvm-cov tells an instrumented binary where
/// to write its profile, so its presence at *runtime* is the instrumented
/// build telling us about itself. A compile-time `cfg` would not survive into
/// the child processes this harness spawns.
fn allow_for_instrumentation(base: Duration) -> Duration {
    if std::env::var_os("LLVM_PROFILE_FILE").is_some() {
        base * 4
    } else {
        base
    }
}

/// Wait for `path`, giving up early if `writer` dies first.
///
/// Watching only the path is what made #1114 expensive to read: when the
/// server panicked during startup, the marker it owed simply never arrived,
/// so the failure surfaced a minute later as a timeout in a different process
/// and a different file. The exit status is the actual answer and it is
/// available immediately; waiting out the clock only buries it.
fn wait_for_file_from(path: &Path, timeout: Duration, writer: &mut ChildGuard) {
    let timeout = allow_for_instrumentation(timeout);
    let started = Instant::now();
    let deadline = started + timeout;
    while !path.exists() {
        if let Some(status) = writer.exited() {
            // Re-check once: the child may have written the marker and exited
            // between the two observations, which is success, not failure.
            if path.exists() {
                return;
            }
            panic!(
                "{} process exited with {status} before writing {path:?} \
                 (waited {:.1?}); its own failure is above this one",
                writer.label,
                started.elapsed(),
            );
        }
        if Instant::now() >= deadline {
            panic!("{}", readiness_failure(path, started.elapsed(), timeout));
        }
        thread::sleep(Duration::from_millis(10));
    }
}

/// Say what was actually observed when a readiness wait gave up.
///
/// A bare "timed out waiting for X" cannot be told apart from a real hang
/// without re-running the job, which is most of what made #1114 expensive: the
/// only way to classify a red Coverage run was to check whether `main` had
/// failed the same way recently. Naming what is on disk distinguishes "the
/// server never started" from "the server started and is slow" from "it wrote
/// the file somewhere else" -- at the moment of failure, in the log.
fn readiness_failure(path: &Path, waited: Duration, timeout: Duration) -> String {
    let instrumented = std::env::var_os("LLVM_PROFILE_FILE").is_some();
    let parent = path.parent();
    let parent_state = match parent {
        Some(dir) if dir.exists() => match std::fs::read_dir(dir) {
            Ok(entries) => {
                let mut names: Vec<String> = entries
                    .flatten()
                    .map(|entry| entry.file_name().to_string_lossy().into_owned())
                    .collect();
                names.sort();
                if names.is_empty() {
                    "exists, empty".to_owned()
                } else {
                    format!("contains {names:?}")
                }
            }
            Err(error) => format!("exists, unreadable: {error}"),
        },
        Some(_) => "does not exist".to_owned(),
        None => "no parent".to_owned(),
    };
    format!(
        "timed out waiting for readiness marker {path:?} after {waited:.1?}          (limit {timeout:.1?}{}); parent directory {parent_state}",
        if instrumented {
            ", instrumented"
        } else {
            ", not instrumented"
        }
    )
}

/// Kill-on-drop child wrapper so a panicking benchmark never leaks the
/// server process.
struct ChildGuard {
    child: Option<Child>,
    label: &'static str,
}

impl ChildGuard {
    fn spawn(mut command: Command, label: &'static str) -> Self {
        let child = command
            .spawn()
            .unwrap_or_else(|err| panic!("failed to spawn {label} process: {err}"));
        Self {
            child: Some(child),
            label,
        }
    }

    /// The child's exit status, if it has already finished.
    ///
    /// Non-blocking on purpose: this is asked while waiting for something the
    /// child is supposed to produce, and blocking here would be the hang it
    /// exists to detect.
    fn exited(&mut self) -> Option<std::process::ExitStatus> {
        let child = self.child.as_mut()?;
        child.try_wait().ok().flatten()
    }

    fn wait_success(&mut self) {
        let mut child = self.child.take().expect("child already waited");
        let status = child
            .wait()
            .unwrap_or_else(|err| panic!("failed to wait for {} process: {err}", self.label));
        assert!(
            status.success(),
            "{} process exited with {status}",
            self.label
        );
    }
}

impl Drop for ChildGuard {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

// ---------------------------------------------------------------------------
// Server role: the production serve loop plus the backend side, in one
// real OS process (the topology `serve_registered_backend` supports).
// ---------------------------------------------------------------------------

fn run_server(args: &[String]) {
    match args.first().map(String::as_str) {
        Some("handoff") => {
            let [broker_socket, backend_endpoint, handoff_endpoint, ready_file, services] =
                &args[1..]
            else {
                panic!(
                    "server handoff requires <broker-socket> <backend-endpoint> \
                     <handoff-endpoint> <ready-file> <service-def-dir>"
                );
            };
            run_handoff_server(
                broker_socket,
                backend_endpoint,
                handoff_endpoint,
                Path::new(ready_file),
                Path::new(services),
            );
        }
        Some("reconnect") => {
            let [broker_socket, backend_endpoint, ready_file, services] = &args[1..] else {
                panic!(
                    "server reconnect requires <broker-socket> <backend-endpoint> \
                     <ready-file> <service-def-dir>"
                );
            };
            run_reconnect_server(
                broker_socket,
                backend_endpoint,
                Path::new(ready_file),
                Path::new(services),
            );
        }
        other => panic!("unknown server mode {other:?}"),
    }
}

fn serve_config(broker_socket: &str, backend_endpoint: &str, services: &Path) -> BrokerServeConfig {
    BrokerServeConfig::new(
        broker_socket,
        SERVICE_NAME,
        SERVICE_VERSION,
        backend_endpoint,
        TOTAL_CONNECTIONS,
    )
    .expect("serve config")
    .with_service_definition_dir(services)
    // #1114: the serve loop probes its own backend endpoint before it can
    // report ready, and 500 ms is a budget for an uninstrumented backend.
    // Under coverage every function entry writes a counter, the probe times
    // out, and the server dies before writing its ready file -- which the
    // driver reports 60 s later, in a different process, as a readiness
    // timeout. Scaled here rather than raised in the library, so a genuinely
    // dead backend is still detected in 500 ms for every other caller.
    .with_endpoint_probe_timeout(allow_for_instrumentation(DEFAULT_ENDPOINT_PROBE_TIMEOUT))
}

/// Handoff-mode server: answer the startup endpoint probe, run the
/// production serve loop with the handoff endpoint configured, and serve
/// one offer/ACK handoff exchange (plus adopted-connection probe/reply)
/// per client connection.
fn run_handoff_server(
    broker_socket: &str,
    backend_endpoint: &str,
    handoff_endpoint: &str,
    ready_file: &Path,
    services: &Path,
) {
    // Bind both backend listeners before the serve loop starts: the
    // startup probe fires during serve startup and the handoff endpoint
    // is dialed once per negotiated connection.
    let handoff_listener = bind_socket(handoff_endpoint).expect("bind handoff endpoint");
    let probe_listener = bind_socket(backend_endpoint).expect("bind backend endpoint");
    let probe_thread = spawn_probe_answer(probe_listener, backend_endpoint.to_owned());
    let handoff_endpoint_owned = handoff_endpoint.to_owned();
    let handoff_thread = thread::spawn(move || -> io::Result<()> {
        for _ in 0..TOTAL_CONNECTIONS {
            let mut stream = handoff_listener.accept()?;
            serve_one_handoff(&mut stream)?;
        }
        cleanup_socket(&handoff_endpoint_owned);
        Ok(())
    });
    std::fs::write(ready_file, b"ready").expect("write ready file");

    let config = serve_config(broker_socket, backend_endpoint, services)
        .with_handoff_endpoint(handoff_endpoint);
    serve_registered_backend(config).expect("serve loop");
    probe_thread.join().expect("probe thread").expect("probe");
    handoff_thread
        .join()
        .expect("handoff thread")
        .expect("handoff exchanges");
}

/// Reconnect-mode server: answer the startup probe, run the production
/// serve loop with handoff disabled (the default), and serve one
/// probe/reply exchange per reconnecting client on the backend endpoint.
fn run_reconnect_server(
    broker_socket: &str,
    backend_endpoint: &str,
    ready_file: &Path,
    services: &Path,
) {
    let probe_listener = bind_socket(backend_endpoint).expect("bind backend endpoint");
    let endpoint = backend_endpoint.to_owned();
    let marker = serving_marker(ready_file);
    let backend_thread = thread::spawn(move || -> io::Result<()> {
        answer_probe_once(probe_listener, &endpoint);
        // Rebind with retry while the just-dropped probe listener may
        // still hold the pipe name.
        let deadline = Instant::now() + allow_for_instrumentation(Duration::from_secs(10));
        let listener = loop {
            match bind_socket(&endpoint) {
                Ok(listener) => break listener,
                Err(err) => {
                    assert!(
                        Instant::now() < deadline,
                        "could not reclaim backend endpoint {endpoint}: {err}"
                    );
                    thread::sleep(Duration::from_millis(10));
                }
            }
        };
        std::fs::write(marker, b"serving")?;
        for _ in 0..TOTAL_CONNECTIONS {
            let mut stream = listener.accept()?;
            let mut probe = [0_u8; 1];
            stream.read_exact(&mut probe)?;
            if probe != [CLIENT_PROBE] {
                return Err(io::Error::other("unexpected probe byte"));
            }
            stream.write_all(&[BACKEND_REPLY])?;
        }
        cleanup_socket(&endpoint);
        Ok(())
    });
    std::fs::write(ready_file, b"ready").expect("write ready file");

    serve_registered_backend(serve_config(broker_socket, backend_endpoint, services))
        .expect("serve loop");
    backend_thread
        .join()
        .expect("backend thread")
        .expect("reconnect exchanges");
}

/// Answer the serve loop's startup endpoint identity probe with this
/// process's real identity, then drop the listener.
fn spawn_probe_answer(
    listener: interprocess::local_socket::Listener,
    backend_endpoint: String,
) -> thread::JoinHandle<io::Result<()>> {
    thread::spawn(move || {
        answer_probe_once(listener, &backend_endpoint);
        Ok(())
    })
}

fn answer_probe_once(listener: interprocess::local_socket::Listener, backend_endpoint: &str) {
    let endpoint = Endpoint {
        namespace_id: BrokerInstanceKey::Shared.id(),
        path: backend_endpoint.into(),
    };
    let daemon = DaemonProcess::current_process(endpoint, Some(30)).expect("server identity");
    let mut stream = listener.accept().expect("accept startup probe");
    handle_endpoint_probe(&mut stream, &daemon).expect("answer startup probe");
    drop(stream);
    cleanup_socket(backend_endpoint);
}

/// Answer one offer through the production backend wire path, accepting
/// with the offered token seeded as pending.
fn respond_accept<S: Write>(stream: &mut S, offer: HandoffOffer) -> io::Result<()> {
    let now = Instant::now();
    let mut pending_tokens = HandoffTokenStore::new();
    let bytes = <[u8; HANDOFF_TOKEN_BYTES]>::try_from(offer.token.as_slice())
        .map_err(|_| io::Error::other("offered token is not 16 bytes"))?;
    let expected_token: HandoffToken = pending_tokens
        .issue_with_random128(now, || Ok(bytes))
        .map_err(io::Error::other)?;
    respond_to_handoff_offer(stream, &mut pending_tokens, expected_token, offer, now)
        .map_err(io::Error::other)?;
    Ok(())
}

/// Serve one broker handoff: take whatever travels ahead of the offer frame,
/// ACK the offer, then prove the adopted connection reaches the client.
fn serve_one_handoff(stream: &mut interprocess::local_socket::Stream) -> io::Result<()> {
    let receipt = legacy_receive_handoff(stream)?;
    let offer = read_handoff_offer(stream).map_err(io::Error::other)?;
    let offered_value = offer.handle_value;
    respond_accept(stream, offer)?;
    let mut adopted = receipt.adopt(offered_value)?;
    let mut probe = [0_u8; 1];
    adopted.read_exact(&mut probe)?;
    if probe != [CLIENT_PROBE] {
        return Err(io::Error::other(
            "unexpected probe byte on adopted connection",
        ));
    }
    adopted.write_all(&[BACKEND_REPLY])
}

// ---------------------------------------------------------------------------
// Socket plumbing (mirrors the broker test harness's socket_common).
// ---------------------------------------------------------------------------

/// Build a unique IPC endpoint name keyed by `label`. Unix endpoints live
/// inside the deployment's owner-private temp directory, and short leaf
/// names keep the whole path inside `sun_path` limits.
fn unique_socket_name(deployment_dir: &Path, label: &str) -> String {
    let suffix = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system clock")
        .as_nanos();

    if endpoint_is_filesystem_backed() {
        let short_suffix = suffix % 1_000_000_000;
        deployment_dir
            .join(format!(
                "rp-{label}-{}-{short_suffix}.sock",
                std::process::id()
            ))
            .to_string_lossy()
            .into_owned()
    } else {
        format!("rpb-v1-{label}-{}-{suffix}", std::process::id())
    }
}

/// Bind a fresh listener on `socket_name`, clearing any stale Unix socket
/// file first.
fn bind_socket(socket_name: &str) -> io::Result<interprocess::local_socket::Listener> {
    if endpoint_is_filesystem_backed() {
        let path = std::path::Path::new(socket_name);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let _ = std::fs::remove_file(path);
    }

    let name = local_socket_name(socket_name)?;
    ListenerOptions::new().name(name).create_sync()
}

fn cleanup_socket(socket_name: &str) {
    if endpoint_is_filesystem_backed() {
        let _ = std::fs::remove_file(socket_name);
    }
}
