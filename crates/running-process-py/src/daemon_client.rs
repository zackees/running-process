//! Minimal fire-and-forget daemon IPC client for process registration.
//!
//! Sends Register/Unregister messages to the running-process daemon without
//! waiting for responses.  If the daemon is not running or the send fails,
//! errors are silently ignored so that the in-memory registry remains the
//! primary tracking mechanism.

use std::io::{self, Read, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;

use prost::Message;
use running_process::client::{IpcEndpoint, IpcStream};
use running_process::proto::daemon::{
    DaemonRequest, RegisterRequest, RequestType, UnregisterRequest,
};

// ---------------------------------------------------------------------------
// Static state
// ---------------------------------------------------------------------------

/// Cached once from the `RUNNING_PROCESS_NO_TRACKING` environment variable.
static TRACKING_CHECKED: AtomicBool = AtomicBool::new(false);
static TRACKING_DISABLED: AtomicBool = AtomicBool::new(false);

/// Monotonically increasing request id.
static REQUEST_ID: AtomicU64 = AtomicU64::new(1);

/// Cached connection to the daemon.  `None` means either never connected or
/// the previous connection was broken and will be retried on next call.
static CONNECTION: Mutex<Option<IpcStream>> = Mutex::new(None);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn is_tracking_enabled() -> bool {
    if !TRACKING_CHECKED.load(Ordering::Relaxed) {
        let disabled = running_process::env_vars::NO_TRACKING
            .string()
            .is_some_and(|v| v == "1" || v.eq_ignore_ascii_case("true"));
        TRACKING_DISABLED.store(disabled, Ordering::Relaxed);
        TRACKING_CHECKED.store(true, Ordering::Release);
    }
    !TRACKING_DISABLED.load(Ordering::Relaxed)
}

fn next_id() -> u64 {
    REQUEST_ID.fetch_add(1, Ordering::Relaxed)
}

fn try_connect() -> Option<IpcStream> {
    let path = running_process::client::paths::socket_path(None);
    let endpoint = running_process::client::paths::make_socket_endpoint(&path).ok()?;
    connect_to(&endpoint).ok()
}

fn connect_to(endpoint: &IpcEndpoint) -> io::Result<IpcStream> {
    let conn = IpcStream::connect(endpoint)?;
    conn.set_nonblocking(true)?;
    Ok(conn)
}

fn send_to_daemon(request: &DaemonRequest) {
    if !is_tracking_enabled() {
        return;
    }

    let mut guard = match CONNECTION.lock() {
        Ok(g) => g,
        Err(_) => return, // poisoned mutex — silently give up
    };

    // Ensure we have a connection (lazy connect / reconnect).
    if guard.is_none() {
        *guard = try_connect();
    }
    let conn = match guard.as_mut() {
        Some(c) => c,
        None => return, // daemon not running — silently skip
    };

    if send_notification(conn, request).is_err() {
        // Backpressure may have interrupted a frame. Never append the next
        // notification to a partial request.
        *guard = None;
    }
}

fn send_notification(conn: &mut IpcStream, request: &DaemonRequest) -> io::Result<()> {
    // The daemon replies to every registration. Left unread, its send queue
    // fills and it stops reading our requests. No caller needs these replies,
    // so discard a bounded chunk before each write, even across frame boundaries.
    match conn.read(&mut [0; 8192]) {
        Ok(_) => {}
        Err(e) if e.kind() == io::ErrorKind::WouldBlock => {}
        Err(e) => return Err(e),
    }

    // Write directly to the unbuffered stream. Flushing a Windows named pipe
    // can wait for the peer to consume the bytes even in nonblocking mode.
    let payload = request.encode_to_vec();
    conn.write_all(&(payload.len() as u32).to_be_bytes())?;
    conn.write_all(&payload)
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/// Notify the daemon that a process has been registered.  Fire-and-forget.
pub fn daemon_register(pid: u32, created_at: f64, kind: &str, command: &str, cwd: Option<&str>) {
    let request = DaemonRequest {
        id: next_id(),
        r#type: RequestType::Register as i32,
        protocol_version: 1,
        client_name: "running-process-py".to_string(),
        register: Some(RegisterRequest {
            pid,
            created_at,
            kind: kind.to_string(),
            command: command.to_string(),
            cwd: cwd.unwrap_or("").to_string(),
            originator: String::new(),
            containment: "contained".to_string(),
        }),
        ..Default::default()
    };
    send_to_daemon(&request);
}

/// Notify the daemon that a process has been unregistered.  Fire-and-forget.
pub fn daemon_unregister(pid: u32) {
    let request = DaemonRequest {
        id: next_id(),
        r#type: RequestType::Unregister as i32,
        protocol_version: 1,
        client_name: "running-process-py".to_string(),
        unregister: Some(UnregisterRequest { pid }),
        ..Default::default()
    };
    send_to_daemon(&request);
}

#[cfg(test)]
mod tests {
    use super::*;
    use running_process::client::IpcListener;
    use running_process::proto::daemon::DaemonResponse;
    use std::sync::mpsc;
    use std::time::Duration;

    #[test]
    fn repeated_notifications_do_not_fill_daemon_reply_queue() {
        const COUNT: u64 = 4096;
        let endpoint = IpcEndpoint::test("py-tracking").unwrap();
        let listener = IpcListener::bind(&endpoint).unwrap();
        let (progress, replies) = mpsc::channel();
        let daemon = std::thread::spawn(move || {
            let mut peer = listener.accept().unwrap();
            for id in 1..=COUNT {
                let mut len = [0; 4];
                peer.read_exact(&mut len).unwrap();
                let mut payload = vec![0; u32::from_be_bytes(len) as usize];
                peer.read_exact(&mut payload).unwrap();
                assert_eq!(DaemonRequest::decode(&*payload).unwrap().id, id);
                let reply = DaemonResponse {
                    request_id: id,
                    message: "ok".repeat(128),
                    ..Default::default()
                }
                .encode_to_vec();
                peer.write_all(&(reply.len() as u32).to_be_bytes()).unwrap();
                peer.write_all(&reply).unwrap();
                progress.send(id).unwrap();
            }
        });
        let mut conn = connect_to(&endpoint).unwrap();
        for id in 1..=COUNT {
            let request = DaemonRequest {
                id,
                r#type: RequestType::Unregister as i32,
                unregister: Some(UnregisterRequest { pid: 1234 }),
                ..Default::default()
            };
            send_notification(&mut conn, &request).unwrap();
            // Pace the sender so only an unread response queue can stall the peer.
            assert_eq!(replies.recv_timeout(Duration::from_secs(5)).unwrap(), id);
        }
        daemon.join().unwrap();
    }

    #[test]
    fn unresponsive_daemon_cannot_block_process_registration() {
        let endpoint = IpcEndpoint::test("py-stalled").unwrap();
        let listener = IpcListener::bind(&endpoint).unwrap();
        let (done, result) = mpsc::channel();
        let sender = std::thread::spawn(move || {
            let mut conn = connect_to(&endpoint).unwrap();
            let request = DaemonRequest {
                id: 1,
                r#type: RequestType::Register as i32,
                register: Some(RegisterRequest {
                    command: "x".repeat(4096),
                    ..Default::default()
                }),
                ..Default::default()
            };
            let backpressured = (0..4096).any(|_| send_notification(&mut conn, &request).is_err());
            done.send(backpressured).unwrap();
        });
        let _stalled_peer = listener.accept().unwrap();
        assert!(result.recv_timeout(Duration::from_secs(5)).unwrap());
        sender.join().unwrap();
    }
}
