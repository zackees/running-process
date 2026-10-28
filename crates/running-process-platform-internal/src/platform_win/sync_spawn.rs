use std::ffi::{OsStr, OsString};
use std::io;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle as StdOwnedHandle, RawHandle};
use std::process::{ChildStderr, ChildStdin, ChildStdout, Command};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use winapi::shared::minwindef::{BOOL, DWORD, FALSE, TRUE};
use winapi::um::fileapi::{CreateFileW, OPEN_EXISTING};
use winapi::um::handleapi::{CloseHandle, DuplicateHandle, INVALID_HANDLE_VALUE};
use winapi::um::jobapi2::{
    AssignProcessToJobObject, CreateJobObjectW, QueryInformationJobObject, SetInformationJobObject,
};
use winapi::um::minwinbase::SECURITY_ATTRIBUTES;
use winapi::um::namedpipeapi::CreateNamedPipeW;
use winapi::um::processenv::GetStdHandle;
use winapi::um::processthreadsapi::{
    CreateProcessW, DeleteProcThreadAttributeList, GetCurrentProcess, GetCurrentProcessId,
    GetExitCodeProcess, InitializeProcThreadAttributeList, ResumeThread, TerminateProcess,
    UpdateProcThreadAttribute, LPPROC_THREAD_ATTRIBUTE_LIST, PROCESS_INFORMATION,
};
use winapi::um::synchapi::WaitForSingleObject;
use winapi::um::winbase::{
    CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, CREATE_SUSPENDED,
    CREATE_UNICODE_ENVIRONMENT, DETACHED_PROCESS, EXTENDED_STARTUPINFO_PRESENT,
    FILE_FLAG_FIRST_PIPE_INSTANCE, FILE_FLAG_OVERLAPPED, INFINITE, PIPE_ACCESS_INBOUND,
    PIPE_ACCESS_OUTBOUND, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE,
    PIPE_WAIT, STARTF_USESTDHANDLES, STARTUPINFOEXW, STD_ERROR_HANDLE, STD_INPUT_HANDLE,
    STD_OUTPUT_HANDLE, WAIT_OBJECT_0,
};
use winapi::um::winnt::{
    JobObjectExtendedLimitInformation, DUPLICATE_SAME_ACCESS, FILE_SHARE_READ, FILE_SHARE_WRITE,
    GENERIC_READ, GENERIC_WRITE, HANDLE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};

// PROC_THREAD_ATTRIBUTE_HANDLE_LIST = ProcThreadAttributeValue(2, FALSE,
// TRUE, FALSE) = 0x00020002.
const PROC_THREAD_ATTRIBUTE_HANDLE_LIST: usize = 0x00020002;
const STILL_ACTIVE: u32 = 259;

pub struct OwnedHandle(HANDLE);

impl OwnedHandle {
    pub fn as_raw(&self) -> HANDLE {
        self.0
    }

    /// Take the raw handle without dropping it (caller owns it now).
    pub fn into_raw(self) -> HANDLE {
        let h = self.0;
        std::mem::forget(self);
        h
    }
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if !self.0.is_null() && self.0 != INVALID_HANDLE_VALUE {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

unsafe impl Send for OwnedHandle {}
unsafe impl Sync for OwnedHandle {}

// ── Typed pipe handles ──────────────────────────────────────────────────────
//
// The bug fixed in issue #115 was: an `OwnedHandle` produced by `CreatePipe`
// (synchronous-only) was passed to `ChildStdout::from(...)` (which uses
// overlapped/alertable I/O via `alertable_io_internal`). The mismatch
// silently drops every write after the first.
//
// The fix below makes that mismatch a compile error:
//
// - `OverlappedHandle` — a `HANDLE` *known* to support overlapped I/O.
//   Construction is restricted to [`create_pipe_pair`], which creates the
//   parent end via `CreateNamedPipeW(... FILE_FLAG_OVERLAPPED ...)`.
//   `ChildStdin` / `ChildStdout` / `ChildStderr` can ONLY be built from
//   an `OverlappedHandle`.
//
// - `SyncHandle` — a `HANDLE` *known* to be opened without
//   `FILE_FLAG_OVERLAPPED`. Safe to give a spawned child as a stdio slot.
//
// Both wrap a raw [`OwnedHandle`] (so they own & close it on Drop) and
// expose no public conversion that would let a caller bypass the
// invariant.

/// A handle known to support overlapped (asynchronous) I/O.
///
/// The only constructor is [`create_pipe_pair`]; the only consumers are
/// [`OverlappedHandle::into_child_stdin`] / `..._stdout` / `..._stderr`.
/// This guarantees that any `ChildStdin` / `ChildStdout` / `ChildStderr`
/// we hand back to a caller wraps a handle that Rust stdlib's
/// `alertable_io_internal` reader can actually drive without silently
/// dropping writes (issue #115).
pub struct OverlappedHandle(OwnedHandle);

impl OverlappedHandle {
    pub fn into_child_stdin(self) -> ChildStdin {
        let raw = self.0.into_raw() as RawHandle;
        let owned = unsafe { StdOwnedHandle::from_raw_handle(raw) };
        ChildStdin::from(owned)
    }

    pub fn into_child_stdout(self) -> ChildStdout {
        let raw = self.0.into_raw() as RawHandle;
        let owned = unsafe { StdOwnedHandle::from_raw_handle(raw) };
        ChildStdout::from(owned)
    }

    pub fn into_child_stderr(self) -> ChildStderr {
        let raw = self.0.into_raw() as RawHandle;
        let owned = unsafe { StdOwnedHandle::from_raw_handle(raw) };
        ChildStderr::from(owned)
    }
}

/// A handle known to be opened **without** `FILE_FLAG_OVERLAPPED`.
///
/// Suitable for the child end of a pipe: the child uses synchronous
/// `ReadFile` / `WriteFile` via plain `println!` / `stdin.read_line(..)`.
/// Passing a `SyncHandle` to anything that expects overlapped I/O
/// (Rust's `ChildStdin` / `ChildStdout` / `ChildStderr`, for instance)
/// is impossible by construction — there is no public conversion.
pub struct SyncHandle(OwnedHandle);

impl SyncHandle {
    /// Drop the `SyncHandle` claim and recover the raw owner.
    ///
    /// Used internally when the child-side handle is about to be passed
    /// to `CreateProcessW` via `STARTUPINFOEXW.hStdInput` / `hStdOutput`
    /// / `hStdError` — at that point we no longer need the type-level
    /// proof, only the inheritable raw `HANDLE`.
    fn into_owned(self) -> OwnedHandle {
        self.0
    }
}

/// Direction parameter for [`create_pipe_pair`].
#[derive(Clone, Copy)]
enum PipeDir {
    /// stdin: parent writes, child reads.
    ParentWritesChildReads,
    /// stdout/stderr: child writes, parent reads.
    ChildWritesParentReads,
}

fn open_nul(write: bool) -> io::Result<OwnedHandle> {
    let path: Vec<u16> = OsStr::new("NUL")
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let mut sa: SECURITY_ATTRIBUTES = unsafe { std::mem::zeroed() };
    sa.nLength = std::mem::size_of::<SECURITY_ATTRIBUTES>() as DWORD;
    sa.bInheritHandle = TRUE as BOOL;
    let access = if write { GENERIC_WRITE } else { GENERIC_READ };
    let h = unsafe {
        CreateFileW(
            path.as_ptr(),
            access,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            &mut sa as *mut SECURITY_ATTRIBUTES,
            OPEN_EXISTING,
            0,
            std::ptr::null_mut(),
        )
    };
    if h.is_null() || h == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    Ok(OwnedHandle(h))
}

/// Create a pipe pair whose parent end supports overlapped I/O (so Rust's
/// `ChildStdin` / `ChildStdout` / `ChildStderr` — which use `ReadFileEx` +
/// alertable `SleepEx` via `alertable_io_internal` — can drive it without
/// silently dropping writes after the first transfer) and whose child end
/// is synchronous + inheritable.
///
/// Returns `(parent_end, child_end)` with the proof carried in the types:
/// [`OverlappedHandle`] for the parent side (only thing that can be
/// turned into a `ChildStdin/Stdout/Stderr`), [`SyncHandle`] for the
/// child side (which goes into `STARTUPINFOEXW`).
fn create_pipe_pair(dir: PipeDir) -> io::Result<(OverlappedHandle, SyncHandle)> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static PIPE_COUNTER: AtomicU64 = AtomicU64::new(0);

    let counter = PIPE_COUNTER.fetch_add(1, Ordering::Relaxed);
    let pid = unsafe { GetCurrentProcessId() };
    let name = format!(r"\\.\pipe\running-process-{pid}-{counter}");
    let name_w: Vec<u16> = OsStr::new(&name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();

    let (parent_open_mode, child_access) = match dir {
        PipeDir::ParentWritesChildReads => (PIPE_ACCESS_OUTBOUND, GENERIC_READ),
        PipeDir::ChildWritesParentReads => (PIPE_ACCESS_INBOUND, GENERIC_WRITE),
    };

    // Parent end: overlapped/async, not inheritable (default SA = NULL).
    let parent = unsafe {
        CreateNamedPipeW(
            name_w.as_ptr(),
            parent_open_mode | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1,         // nMaxInstances: only one client
            64 * 1024, // nOutBufferSize
            64 * 1024, // nInBufferSize
            0,         // nDefaultTimeOut: use default (50 ms)
            std::ptr::null_mut(),
        )
    };
    if parent.is_null() || parent == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    let parent = OverlappedHandle(OwnedHandle(parent));

    // Child end: synchronous, inheritable.
    let mut child_sa: SECURITY_ATTRIBUTES = unsafe { std::mem::zeroed() };
    child_sa.nLength = std::mem::size_of::<SECURITY_ATTRIBUTES>() as DWORD;
    child_sa.bInheritHandle = TRUE as BOOL;
    child_sa.lpSecurityDescriptor = std::ptr::null_mut();

    let child = unsafe {
        CreateFileW(
            name_w.as_ptr(),
            child_access,
            0, // no sharing
            &mut child_sa as *mut SECURITY_ATTRIBUTES,
            OPEN_EXISTING,
            0, // synchronous (no FILE_FLAG_OVERLAPPED)
            std::ptr::null_mut(),
        )
    };
    if child.is_null() || child == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    let child = SyncHandle(OwnedHandle(child));

    Ok((parent, child))
}

/// Duplicate a handle into an inheritable copy in the current process.
fn dup_inheritable(src: HANDLE) -> io::Result<OwnedHandle> {
    let current = unsafe { GetCurrentProcess() };
    let mut out: HANDLE = std::ptr::null_mut();
    let ok = unsafe {
        DuplicateHandle(
            current,
            src,
            current,
            &mut out as *mut HANDLE,
            0,
            TRUE as BOOL,
            DUPLICATE_SAME_ACCESS,
        )
    };
    if ok == FALSE {
        return Err(io::Error::last_os_error());
    }
    Ok(OwnedHandle(out))
}

/// One stdio slot resolved to a child-inheritable handle plus an
/// optional parent-side pipe end the caller will receive.
struct ResolvedSlot {
    /// The handle the child will see in this stdio slot. Inheritable.
    /// Generic `OwnedHandle` because the three non-pipe variants
    /// (Null/Parent/Handle) produce ordinary inheritable handles whose
    /// overlapped-ness we don't track.
    child_handle: OwnedHandle,
    /// Set only for [`crate::platform::process::StdioSource::Pipe`]: the parent-side end
    /// of a freshly-created pipe. Typed as [`OverlappedHandle`] so it
    /// can ONLY be turned into a `ChildStdin/Stdout/Stderr` (issue #115).
    parent_end: Option<OverlappedHandle>,
}

enum SlotDir {
    Stdin,
    Stdout,
    Stderr,
}

fn resolve_slot(
    slot: &crate::platform::process::StdioSource<'_>,
    dir: SlotDir,
) -> io::Result<ResolvedSlot> {
    match slot {
        crate::platform::process::StdioSource::Null => {
            let write = !matches!(dir, SlotDir::Stdin);
            Ok(ResolvedSlot {
                child_handle: open_nul(write)?,
                parent_end: None,
            })
        }
        crate::platform::process::StdioSource::Parent => {
            let std_handle = match dir {
                SlotDir::Stdin => STD_INPUT_HANDLE,
                SlotDir::Stdout => STD_OUTPUT_HANDLE,
                SlotDir::Stderr => STD_ERROR_HANDLE,
            };
            let src = unsafe { GetStdHandle(std_handle) };
            if src.is_null() || src == INVALID_HANDLE_VALUE {
                // No real parent handle (e.g. detached parent). Fall
                // back to NUL — child still gets a valid slot.
                let write = !matches!(dir, SlotDir::Stdin);
                return Ok(ResolvedSlot {
                    child_handle: open_nul(write)?,
                    parent_end: None,
                });
            }
            Ok(ResolvedSlot {
                child_handle: dup_inheritable(src)?,
                parent_end: None,
            })
        }
        crate::platform::process::StdioSource::File(file) => {
            let raw = file.as_raw_handle() as HANDLE;
            Ok(ResolvedSlot {
                child_handle: dup_inheritable(raw)?,
                parent_end: None,
            })
        }
        crate::platform::process::StdioSource::Pipe => {
            // Use the typed pipe constructor: parent end is provably
            // `OverlappedHandle` (the only thing that can be turned into
            // a Rust `ChildStdin/Stdout/Stderr`); child end is provably
            // `SyncHandle`. This makes the issue-#115 mismatch (sync
            // handle → ChildStdout reader using alertable_io_internal,
            // silent multi-write loss) a compile-time impossibility.
            let pipe_dir = match dir {
                SlotDir::Stdin => PipeDir::ParentWritesChildReads,
                SlotDir::Stdout | SlotDir::Stderr => PipeDir::ChildWritesParentReads,
            };
            let (parent_end, child_end) = create_pipe_pair(pipe_dir)?;
            Ok(ResolvedSlot {
                child_handle: child_end.into_owned(),
                parent_end: Some(parent_end),
            })
        }
    }
}

fn resolve_daemon_slot(
    slot: &crate::platform::process::DaemonStdioSource<'_>,
    dir: SlotDir,
) -> io::Result<OwnedHandle> {
    match slot {
        crate::platform::process::DaemonStdioSource::Null => {
            open_nul(!matches!(dir, SlotDir::Stdin))
        }
        crate::platform::process::DaemonStdioSource::File(file) => {
            dup_inheritable(file.as_raw_handle() as HANDLE)
        }
    }
}

pub struct SpawnedInner {
    process: Option<OwnedHandle>,
    job: Option<OwnedHandle>,
    // Held so the watcher knows what to close after drain_timeout.
    // None after watcher has been kicked.
    _drain_keepalive: Option<Arc<()>>,
}

impl SpawnedInner {
    pub fn kill(&self) -> io::Result<()> {
        if let Some(h) = self.process.as_ref() {
            let ok = unsafe { TerminateProcess(h.as_raw(), 1) };
            if ok == FALSE {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(())
    }

    pub fn wait(&self) -> io::Result<i32> {
        let Some(h) = self.process.as_ref() else {
            return Err(io::Error::other("child handle absent"));
        };
        wait_inner(h)
    }

    pub fn try_wait(&self) -> io::Result<Option<i32>> {
        let Some(h) = self.process.as_ref() else {
            return Ok(None);
        };
        try_wait_inner(h)
    }

    /// Called from Drop: close the Job Object handle, which (with
    /// KILL_ON_JOB_CLOSE) terminates the child and any descendants
    /// still in the job.
    pub fn shutdown(&mut self) {
        // Drop the Job Object handle first; KILL_ON_JOB_CLOSE will
        // terminate every assigned process.
        drop(self.job.take());
        // Then drop our process handle.
        drop(self.process.take());
    }
}

impl crate::platform::process::SpawnedChildControl for SpawnedInner {
    fn retain_exit_identity(&mut self) -> io::Result<()> {
        // Windows process and Job handles retain identity until closed.
        Ok(())
    }

    fn release_after_success(&mut self) -> io::Result<()> {
        match self.try_wait()? {
            Some(0) => self.release_after_exit(),
            Some(_) => Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "leader did not exit successfully",
            )),
            None => Err(io::Error::new(
                io::ErrorKind::WouldBlock,
                "leader is still running",
            )),
        }
    }

    fn release_after_exit(&mut self) -> io::Result<()> {
        if self.try_wait()?.is_none() {
            return Err(io::Error::new(
                io::ErrorKind::WouldBlock,
                "leader is still running",
            ));
        }
        let job = self
            .job
            .as_ref()
            .ok_or_else(|| io::Error::other("owned job absent"))?;
        // SAFETY: info is writable and its size matches the queried job class.
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32;
        if unsafe {
            QueryInformationJobObject(
                job.as_raw(),
                JobObjectExtendedLimitInformation,
                (&mut info as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                size,
                std::ptr::null_mut(),
            )
        } == FALSE
        {
            return Err(io::Error::last_os_error());
        }
        info.BasicLimitInformation.LimitFlags &= !JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        // SAFETY: info came from this job and only its kill-on-close bit changed.
        if unsafe {
            SetInformationJobObject(
                job.as_raw(),
                JobObjectExtendedLimitInformation,
                (&mut info as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                size,
            )
        } == FALSE
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    #[cfg(feature = "independent-spawn")]
    fn detach(&mut self) -> io::Result<()> {
        let Some(job) = &self.job else {
            return Err(io::Error::other("owned job absent"));
        };
        // SAFETY: this private job was created with only these two flags.
        // Clear KILL_ON_JOB_CLOSE while retaining breakaway policy at commit.
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        // SAFETY: valid owned job and an initialized, correctly sized buffer.
        if unsafe {
            SetInformationJobObject(
                job.as_raw(),
                JobObjectExtendedLimitInformation,
                (&mut info as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&info) as u32,
            )
        } == FALSE
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
    fn kill_tree(&mut self) -> io::Result<()> {
        let Some(job) = &self.job else {
            return self.kill();
        };
        // SAFETY: the job handle is owned and remains open through termination.
        if unsafe { winapi::um::jobapi2::TerminateJobObject(job.as_raw(), 1) } == FALSE {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
    fn kill(&mut self) -> io::Result<()> {
        SpawnedInner::kill(self)
    }

    fn wait(&mut self) -> io::Result<i32> {
        SpawnedInner::wait(self)
    }

    fn try_wait(&mut self) -> io::Result<Option<i32>> {
        SpawnedInner::try_wait(self)
    }

    fn shutdown(&mut self) {
        SpawnedInner::shutdown(self);
    }
}

pub fn spawn_sync_daemon(
    command: &mut Command,
    stdio: crate::platform::process::DaemonStdio<'_>,
    environment: crate::platform::process::SyncEnvironment,
    breakaway: bool,
) -> io::Result<crate::platform::process::DaemonChild> {
    let stdin = open_nul(false)?;
    let stdout = resolve_daemon_slot(&stdio.stdout, SlotDir::Stdout)?;
    let stderr = resolve_daemon_slot(&stdio.stderr, SlotDir::Stderr)?;
    let (handle, _thread, pid) = create_process_inner(
        command,
        &stdin,
        &stdout,
        &stderr,
        CreateMode::Daemon {
            breakaway,
            suspended: false,
        },
        environment,
    )?;
    Ok(crate::platform::process::DaemonChild {
        pid,
        inner: Box::new(OwnedHandle(handle)),
    })
}

pub fn spawn_sync_daemon_with_inheritance(
    command: &mut Command,
    stdio: crate::platform::process::DaemonStdio<'_>,
    environment: crate::platform::process::SyncEnvironment,
    breakaway: bool,
    _inheritance: crate::platform::process::DaemonExecInheritance,
) -> io::Result<crate::platform::process::DaemonChild> {
    spawn_sync_daemon(command, stdio, environment, breakaway)
}

pub fn spawn_sync(
    command: &mut Command,
    stdio: crate::platform::process::SpawnStdio<'_>,
    environment: crate::platform::process::SyncEnvironment,
) -> io::Result<crate::platform::process::SpawnedChild> {
    let mode = CreateMode::Contained {
        show_console: stdio.show_console,
    };
    spawn_sync_owned(command, stdio, environment, mode)
}

#[cfg(feature = "independent-spawn")]
pub(crate) fn spawn_sync_owned_daemon(
    command: &mut Command,
    stdio: crate::platform::process::SpawnStdio<'_>,
    environment: crate::platform::process::SyncEnvironment,
) -> io::Result<crate::platform::process::SpawnedChild> {
    spawn_sync_owned(
        command,
        stdio,
        environment,
        CreateMode::Daemon {
            breakaway: false,
            suspended: true,
        },
    )
}

fn spawn_sync_owned(
    command: &mut Command,
    stdio: crate::platform::process::SpawnStdio<'_>,
    environment: crate::platform::process::SyncEnvironment,
    mode: CreateMode,
) -> io::Result<crate::platform::process::SpawnedChild> {
    let stdin_slot = resolve_slot(&stdio.stdin, SlotDir::Stdin)?;
    let stdout_slot = resolve_slot(&stdio.stdout, SlotDir::Stdout)?;
    let stderr_slot = resolve_slot(&stdio.stderr, SlotDir::Stderr)?;

    let (process, thread, pid) = create_process_inner(
        command,
        &stdin_slot.child_handle,
        &stdout_slot.child_handle,
        &stderr_slot.child_handle,
        mode,
        environment,
    )?;

    // Build the per-spawn Job Object and assign BEFORE ResumeThread so
    // the child cannot spawn grandchildren outside the job.
    let job = match create_job_object() {
        Ok(job) => job,
        Err(error) => {
            // SAFETY: these uniquely owned handles belong to our still-
            // suspended child; no user code has executed yet.
            unsafe {
                TerminateProcess(process, 1);
                CloseHandle(thread);
                CloseHandle(process);
            }
            return Err(error);
        }
    };
    let ok = unsafe { AssignProcessToJobObject(job.as_raw(), process) };
    if ok == FALSE {
        let err = io::Error::last_os_error();
        unsafe {
            TerminateProcess(process, 1);
            CloseHandle(thread);
            CloseHandle(process);
        }
        return Err(err);
    }

    // Now safe to start the child.
    // SAFETY: the initial thread is suspended and owned until this point.
    let resumed = unsafe { ResumeThread(thread) };
    if resumed == u32::MAX {
        let error = io::Error::last_os_error();
        // SAFETY: on resume failure the child is still ours to terminate.
        unsafe {
            TerminateProcess(process, 1);
            CloseHandle(thread);
            CloseHandle(process);
        }
        return Err(error);
    }
    // SAFETY: the successfully resumed thread handle is no longer needed.
    unsafe {
        CloseHandle(thread);
    }

    // Convert the parent-side pipe ends, if any, into Rust ChildStdin
    // etc.  The kernel keeps duplicates of the child-side handles via
    // CreateProcessW, so dropping `stdin_slot.child_handle` etc.
    // below is fine. The OverlappedHandle::into_child_* methods are
    // the only conversion paths to a Rust ChildStd* — see #115.
    let stdin_pipe = stdin_slot
        .parent_end
        .map(OverlappedHandle::into_child_stdin);
    let stdout_pipe = stdout_slot
        .parent_end
        .map(OverlappedHandle::into_child_stdout);
    let stderr_pipe = stderr_slot
        .parent_end
        .map(OverlappedHandle::into_child_stderr);

    // Optional drain watcher: wait on process exit, then sleep
    // `drain_timeout`, then close our wrapper-held copies (none on
    // Windows after this point — Rust's ChildStdin/Stdout/Stderr own
    // them).  We still spawn the watcher so callers reading from the
    // pipes see EOF in bounded time after child exit; the watcher's
    // job here is purely the bounded sleep + signaling on drop.
    let drain_keepalive = if let Some(timeout) = stdio.drain_timeout {
        let process_handle = dup_inheritable(process)?;
        let keep = Arc::new(());
        let keep_watcher = Arc::clone(&keep);
        // SAFETY: process_handle is moved into the thread.  We dup it
        // so closing the outer one from shutdown() doesn't break the
        // watcher's wait.
        thread::spawn(move || {
            drain_watcher(process_handle, timeout, keep_watcher);
        });
        Some(keep)
    } else {
        None
    };

    Ok(crate::platform::process::SpawnedChild {
        kill_on_drop: true,
        identity_retained: false,
        released: false,
        stdin: stdin_pipe,
        stdout: stdout_pipe,
        stderr: stderr_pipe,
        pid,
        inner: Box::new(SpawnedInner {
            process: Some(OwnedHandle(process)),
            job: Some(job),
            _drain_keepalive: drain_keepalive,
        }),
    })
}

fn drain_watcher(process_handle: OwnedHandle, timeout: Duration, keep: Arc<()>) {
    // `WAIT_TIMEOUT` (0x102): a single wait slice elapsed without the child
    // exiting. Declared inline to avoid pinning an extra winapi import.
    const WAIT_TIMEOUT: u32 = 0x0000_0102;
    // Wait for the child to exit, but in bounded 1-second slices instead of
    // a single `INFINITE` wait (issue #590, cluster K): a child that never
    // exits — e.g. a descendant that broke away from the Job Object via
    // JOB_OBJECT_LIMIT_BREAKAWAY_OK — would otherwise park this detached
    // watcher thread forever. Bail out promptly once the owning
    // `SpawnedChild` has been dropped (our clone is then the only `Arc`
    // left), since there is nothing left to drain for.
    loop {
        let r = unsafe { WaitForSingleObject(process_handle.as_raw(), 1000) };
        if r != WAIT_TIMEOUT {
            // WAIT_OBJECT_0 (child exited) or a wait failure — stop looping
            // and fall through to the post-mortem drain below.
            break;
        }
        if Arc::strong_count(&keep) == 1 {
            return;
        }
    }
    // Give the pipes a chance to drain post-mortem.
    //
    // #199: intentional — same post-mortem drain semantic as the
    // Unix watcher; this sleep lets the reader threads pick up the
    // last bytes the kernel still has buffered.
    thread::sleep(timeout);
    // process_handle is closed here.  The Rust ChildStdin/Stdout/Stderr
    // pipes owned by the SpawnedChild caller are not in our hands; the
    // child has exited so any reads on those pipes will EOF naturally
    // once the kernel ref-counts the write-ends to zero.
}

enum CreateMode {
    Daemon {
        /// Retain the initial thread for pre-execution rollback Job assignment.
        suspended: bool,
        /// Whether to request `CREATE_BREAKAWAY_FROM_JOB`.
        ///
        /// Opt-in, because "detached daemon" and "escapes my caller's Job
        /// Object" are genuinely different properties and callers want them
        /// independently. A build daemon (zccache/sccache) started beneath an
        /// agent session needs to escape or the kernel kills it when that
        /// session's job closes. A child spawned as a daemon merely to obtain
        /// sanitized handle inheritance must NOT escape — see
        /// `testbins/src/bin/spawner.rs`, which relies on its sleepers staying
        /// in the caller's job so `containment_test` can prove they die with
        /// it.
        breakaway: bool,
    },
    Contained {
        show_console: bool,
    },
}

/// Returns (process_handle, pid). For `Contained` mode the process is
/// Returns `(process_handle, thread_handle, pid)`.
///
/// For [`CreateMode::Daemon`]: `thread_handle` is `null_mut()` (already
/// closed; child is running). For [`CreateMode::Contained`]: child is
/// still suspended; the caller must assign it to a Job Object then call
/// `ResumeThread(thread_handle)` and `CloseHandle(thread_handle)`.
fn create_process_inner(
    command: &mut Command,
    stdin: &OwnedHandle,
    stdout: &OwnedHandle,
    stderr: &OwnedHandle,
    mode: CreateMode,
    environment: crate::platform::process::SyncEnvironment,
) -> io::Result<(HANDLE, HANDLE, u32)> {
    let mut cmdline = build_command_line(command.get_program(), command.get_args());

    let envs: Vec<(OsString, Option<OsString>)> = command
        .get_envs()
        .map(|(k, v)| (k.to_os_string(), v.map(|v| v.to_os_string())))
        .collect();
    let env_block = if envs.is_empty()
        && matches!(
            &environment,
            crate::platform::process::SyncEnvironment::Inherit
        ) {
        // No overrides AND no clear → let the kernel inherit the
        // parent's env block (lpEnvironment=NULL).
        None
    } else {
        // Either we have overrides, or the caller selected a non-inherited
        // base. In both cases build and pass an explicit Unicode block.
        Some(build_env_block(envs, environment)?)
    };

    let cwd_w: Option<Vec<u16>> = command.get_current_dir().map(|p| {
        OsStr::new(p)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    });

    // Initialize the proc-thread attribute list.
    let mut size: usize = 0;
    unsafe {
        InitializeProcThreadAttributeList(std::ptr::null_mut(), 1, 0, &mut size);
    }
    let mut attr_buf: Vec<u8> = vec![0; size];
    let attr_list = attr_buf.as_mut_ptr() as LPPROC_THREAD_ATTRIBUTE_LIST;

    let ok = unsafe { InitializeProcThreadAttributeList(attr_list, 1, 0, &mut size) };
    if ok == FALSE {
        return Err(io::Error::last_os_error());
    }

    let handle_list: [HANDLE; 3] = [stdin.as_raw(), stdout.as_raw(), stderr.as_raw()];
    let ok = unsafe {
        UpdateProcThreadAttribute(
            attr_list,
            0,
            PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            handle_list.as_ptr() as *mut _,
            std::mem::size_of::<[HANDLE; 3]>(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    if ok == FALSE {
        let err = io::Error::last_os_error();
        unsafe { DeleteProcThreadAttributeList(attr_list) };
        return Err(err);
    }

    let mut si: STARTUPINFOEXW = unsafe { std::mem::zeroed() };
    si.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as DWORD;
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    si.StartupInfo.hStdInput = stdin.as_raw();
    si.StartupInfo.hStdOutput = stdout.as_raw();
    si.StartupInfo.hStdError = stderr.as_raw();
    si.lpAttributeList = attr_list;

    let mut pi: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };

    let mut flags: DWORD = EXTENDED_STARTUPINFO_PRESENT;
    match mode {
        CreateMode::Daemon {
            breakaway,
            suspended,
        } => {
            // Daemons are detached from every console and placed in a new
            // process group so Ctrl-C / Ctrl-Break delivered to the parent's
            // console group never reaches them. CREATE_NO_WINDOW can still
            // allocate a hidden conhost; DETACHED_PROCESS is the flag that
            // guarantees the daemon owns no console at all. The two flags
            // must not be combined.
            //
            // CREATE_BREAKAWAY_FROM_JOB is what actually makes a daemon
            // outlive its spawner. Job Object membership is inherited by
            // every descendant at any depth, and our contained jobs carry
            // KILL_ON_JOB_CLOSE — so without breakaway, a daemon spawned
            // anywhere beneath a contained process is terminated by the
            // kernel the moment that job's handle drops, no matter how
            // detached it made itself. Breakaway is the only escape; the
            // job must permit it via JOB_OBJECT_LIMIT_BREAKAWAY_OK, which
            // every job this crate creates now sets.
            flags = daemon_creation_flags(flags, breakaway);
            if suspended {
                flags |= CREATE_SUSPENDED;
            }
        }
        CreateMode::Contained { show_console } => {
            // We need to assign to a Job Object before the child runs.
            flags |= CREATE_SUSPENDED;
            // Default: no console. Caller opts in via show_console to let
            // the child inherit / allocate one (interactive subprocess).
            if !show_console {
                flags |= CREATE_NO_WINDOW;
            }
        }
    }
    if env_block.is_some() {
        flags |= CREATE_UNICODE_ENVIRONMENT;
    }

    let cwd_ptr = cwd_w
        .as_ref()
        .map(|v| v.as_ptr())
        .unwrap_or(std::ptr::null());
    let env_ptr = env_block
        .as_ref()
        .map(|v| v.as_ptr() as *mut winapi::ctypes::c_void)
        .unwrap_or(std::ptr::null_mut());

    // `CREATE_BREAKAWAY_FROM_JOB` is a request, not a guarantee: if the
    // spawner sits inside a Job Object that does *not* set
    // JOB_OBJECT_LIMIT_BREAKAWAY_OK, CreateProcessW fails outright with
    // ERROR_ACCESS_DENIED rather than silently ignoring the flag. Outer
    // jobs we don't control are common (CI runners, container supervisors,
    // debuggers), so retry once without the flag: a daemon that stays
    // contained is strictly better than a daemon that fails to spawn.
    const ERROR_ACCESS_DENIED_CODE: i32 = 5;
    let mut spawn_flags = flags;
    let err = loop {
        let ok = unsafe {
            CreateProcessW(
                std::ptr::null(),
                cmdline.as_mut_ptr(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                TRUE as BOOL,
                spawn_flags,
                env_ptr,
                cwd_ptr,
                &mut si.StartupInfo,
                &mut pi,
            )
        };
        if ok != FALSE {
            break None;
        }
        let err = io::Error::last_os_error();
        if spawn_flags & CREATE_BREAKAWAY_FROM_JOB != 0
            && err.raw_os_error() == Some(ERROR_ACCESS_DENIED_CODE)
        {
            spawn_flags &= !CREATE_BREAKAWAY_FROM_JOB;
            continue;
        }
        break Some(err);
    };
    unsafe {
        DeleteProcThreadAttributeList(attr_list);
    }
    if let Some(err) = err {
        return Err(err);
    }

    // For Contained mode we leave the child suspended and return the
    // thread handle to the caller; the caller assigns to the Job Object
    // then resumes. For Daemon mode (not CREATE_SUSPENDED) the thread is
    // already running and we just close the thread handle here.
    if matches!(
        mode,
        CreateMode::Daemon {
            suspended: false,
            ..
        }
    ) {
        unsafe {
            CloseHandle(pi.hThread);
        }
        Ok((pi.hProcess, std::ptr::null_mut(), pi.dwProcessId))
    } else {
        Ok((pi.hProcess, pi.hThread, pi.dwProcessId))
    }
}

/// Creation flags for a detached daemon, layered onto `base`.
///
/// Split out from the spawn path so the flag composition is unit-testable
/// without actually creating a process. `breakaway` adds
/// `CREATE_BREAKAWAY_FROM_JOB`; see [`CreateMode::Daemon`] for why it is
/// opt-in rather than implied by "daemon".
fn daemon_creation_flags(base: DWORD, breakaway: bool) -> DWORD {
    let flags = base | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP;
    if breakaway {
        flags | CREATE_BREAKAWAY_FROM_JOB
    } else {
        flags
    }
}

#[cfg(test)]
mod daemon_flag_tests {
    use super::*;

    /// Breakaway is what lets a daemon outlive the job its spawner sits in.
    /// Without it, KILL_ON_JOB_CLOSE reaps the daemon when the job closes.
    #[test]
    fn daemon_flags_request_breakaway_when_opted_in() {
        let flags = daemon_creation_flags(EXTENDED_STARTUPINFO_PRESENT, true);
        assert_ne!(flags & CREATE_BREAKAWAY_FROM_JOB, 0);
        assert_ne!(flags & CREATE_NEW_PROCESS_GROUP, 0);
        assert_ne!(flags & DETACHED_PROCESS, 0);
        assert_eq!(flags & CREATE_NO_WINDOW, 0);
    }

    /// The default must NOT break away: `testbin-spawner` spawns sleepers as
    /// daemons purely for handle sanitization and relies on them staying in
    /// the caller's job, which `containment_test` asserts.
    #[test]
    fn daemon_flags_stay_in_job_by_default() {
        let flags = daemon_creation_flags(EXTENDED_STARTUPINFO_PRESENT, false);
        assert_eq!(
            flags & CREATE_BREAKAWAY_FROM_JOB,
            0,
            "breakaway must be opt-in"
        );
        assert_ne!(flags & CREATE_NEW_PROCESS_GROUP, 0);
        assert_ne!(flags & DETACHED_PROCESS, 0);
        assert_eq!(flags & CREATE_NO_WINDOW, 0);
    }

    /// The daemon path must never suspend: nothing resumes it, unlike the
    /// contained path where the caller resumes after assigning the job.
    #[test]
    fn daemon_flags_never_suspend() {
        for breakaway in [true, false] {
            let flags = daemon_creation_flags(EXTENDED_STARTUPINFO_PRESENT, breakaway);
            assert_eq!(flags & CREATE_SUSPENDED, 0);
            assert_ne!(flags & EXTENDED_STARTUPINFO_PRESENT, 0, "base preserved");
        }
    }

    /// The ERROR_ACCESS_DENIED retry must clear only the breakaway bit, so
    /// the fallback spawn is otherwise identical to the first attempt.
    #[test]
    fn breakaway_fallback_clears_only_that_bit() {
        let flags = daemon_creation_flags(EXTENDED_STARTUPINFO_PRESENT, true);
        let fallback = flags & !CREATE_BREAKAWAY_FROM_JOB;
        assert_eq!(fallback & CREATE_BREAKAWAY_FROM_JOB, 0);
        assert_eq!(
            fallback,
            daemon_creation_flags(EXTENDED_STARTUPINFO_PRESENT, false),
            "fallback must equal the non-breakaway flag set"
        );
    }
}

fn create_job_object() -> io::Result<OwnedHandle> {
    let job = unsafe { CreateJobObjectW(std::ptr::null_mut(), std::ptr::null()) };
    if job.is_null() || job == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
    info.BasicLimitInformation.LimitFlags =
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
    let ok = unsafe {
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            (&mut info as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    };
    if ok == FALSE {
        let err = io::Error::last_os_error();
        unsafe { CloseHandle(job) };
        return Err(err);
    }
    Ok(OwnedHandle(job))
}

pub fn terminate(handle: &OwnedHandle) -> io::Result<()> {
    let ok = unsafe { TerminateProcess(handle.as_raw(), 1) };
    if ok == FALSE {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub fn wait(handle: &OwnedHandle) -> io::Result<i32> {
    wait_inner(handle)
}

pub fn try_wait(handle: &OwnedHandle) -> io::Result<Option<i32>> {
    try_wait_inner(handle)
}

impl crate::platform::process::DaemonChildControl for OwnedHandle {
    fn kill(&mut self) -> io::Result<()> {
        terminate(self)
    }

    fn wait(&mut self) -> io::Result<i32> {
        wait(self)
    }

    fn try_wait(&mut self) -> io::Result<Option<i32>> {
        try_wait(self)
    }
}

fn wait_inner(handle: &OwnedHandle) -> io::Result<i32> {
    let rc = unsafe { WaitForSingleObject(handle.as_raw(), INFINITE) };
    if rc != WAIT_OBJECT_0 {
        return Err(io::Error::last_os_error());
    }
    let mut code: DWORD = 0;
    let ok = unsafe { GetExitCodeProcess(handle.as_raw(), &mut code as *mut DWORD) };
    if ok == FALSE {
        return Err(io::Error::last_os_error());
    }
    Ok(code as i32)
}

fn try_wait_inner(handle: &OwnedHandle) -> io::Result<Option<i32>> {
    let mut code: DWORD = 0;
    let ok = unsafe { GetExitCodeProcess(handle.as_raw(), &mut code as *mut DWORD) };
    if ok == FALSE {
        return Err(io::Error::last_os_error());
    }
    if code == STILL_ACTIVE {
        Ok(None)
    } else {
        Ok(Some(code as i32))
    }
}

fn build_command_line<'a>(program: &OsStr, args: impl Iterator<Item = &'a OsStr>) -> Vec<u16> {
    let is_cmd = std::path::Path::new(program)
        .file_name()
        .and_then(OsStr::to_str)
        .is_some_and(|name| {
            name.eq_ignore_ascii_case("cmd") || name.eq_ignore_ascii_case("cmd.exe")
        });
    let args: Vec<Vec<u16>> = args.map(|arg| arg.encode_wide().collect()).collect();
    let mut output =
        crate::windows_argv::quote_arg_wide(&program.encode_wide().collect::<Vec<_>>());
    let mut index = 0;
    while index < args.len() {
        let arg = &args[index];
        output.push(b' ' as u16);
        let script_switch =
            arg.len() == 2 && arg[0] == b'/' as u16 && matches!(arg[1], 0x43 | 0x63 | 0x4b | 0x6b);
        if is_cmd && script_switch {
            // cmd /C and /K interpret a script, not CRT-style argv. Preserve
            // the existing outer-quote policy while retaining raw UTF-16.
            output.extend(arg);
            if index + 1 < args.len() {
                output.extend([b' ' as u16, b'"' as u16]);
                for (offset, part) in args[index + 1..].iter().enumerate() {
                    if offset > 0 {
                        output.push(b' ' as u16);
                    }
                    output.extend(part);
                }
                output.push(b'"' as u16);
            }
            break;
        }
        output.extend(crate::windows_argv::quote_arg_wide(arg));
        index += 1;
    }
    output.push(0);
    output
}

type EnvEntry = (Vec<u16>, OsString);

fn compare_env_names(left: &[u16], right: &[u16]) -> io::Result<std::cmp::Ordering> {
    let left_len = i32::try_from(left.len()).map_err(io::Error::other)?;
    let right_len = i32::try_from(right.len()).map_err(io::Error::other)?;
    // SAFETY: both pointers remain valid for their explicit lengths, and TRUE
    // selects Windows' locale-independent, case-insensitive ordinal ordering.
    let result = unsafe {
        winapi::um::stringapiset::CompareStringOrdinal(
            left.as_ptr(),
            left_len,
            right.as_ptr(),
            right_len,
            TRUE,
        )
    };
    match result {
        1 => Ok(std::cmp::Ordering::Less),
        2 => Ok(std::cmp::Ordering::Equal),
        3 => Ok(std::cmp::Ordering::Greater),
        _ => Err(io::Error::last_os_error()),
    }
}

fn update_env<F>(
    entries: &mut Vec<EnvEntry>,
    key: OsString,
    value: Option<OsString>,
    compare: &mut F,
) -> io::Result<()>
where
    F: FnMut(&[u16], &[u16]) -> io::Result<std::cmp::Ordering>,
{
    let wide: Vec<u16> = key.encode_wide().collect();
    let mut low = 0;
    let mut high = entries.len();
    let mut found = false;
    while low < high {
        let middle = low + (high - low) / 2;
        match compare(&entries[middle].0, &wide)? {
            std::cmp::Ordering::Less => low = middle + 1,
            std::cmp::Ordering::Greater => high = middle,
            std::cmp::Ordering::Equal => {
                low = middle;
                found = true;
                break;
            }
        }
    }
    if found {
        entries.remove(low);
    }
    if let Some(value) = value {
        entries.insert(low, (wide, value));
    }
    Ok(())
}

fn build_env_block(
    overrides: Vec<(OsString, Option<OsString>)>,
    environment: crate::platform::process::SyncEnvironment,
) -> io::Result<Vec<u16>> {
    // Windows environment names are case-insensitive in Unicode, not only
    // ASCII. Keep the block in its required ordinal-insensitive sort order.
    let base = match environment {
        crate::platform::process::SyncEnvironment::Inherit => std::env::vars_os().collect(),
        crate::platform::process::SyncEnvironment::Explicit(base) => base,
    };
    let mut env = Vec::new();
    let mut compare = compare_env_names;
    for (key, value) in base {
        update_env(&mut env, key, Some(value), &mut compare)?;
    }
    for (key, value) in overrides {
        update_env(&mut env, key, value, &mut compare)?;
    }
    let mut block: Vec<u16> = Vec::new();
    for (wide, value) in env {
        block.extend(wide);
        block.push(b'=' as u16);
        block.extend(value.encode_wide());
        block.push(0);
    }
    if block.is_empty() {
        block.push(0);
    }
    block.push(0);
    Ok(block)
}

#[cfg(test)]
mod tests {
    use super::*;

    struct EnvRestore {
        key: String,
        value: Option<OsString>,
    }

    impl Drop for EnvRestore {
        fn drop(&mut self) {
            match &self.value {
                Some(value) => std::env::set_var(&self.key, value),
                None => std::env::remove_var(&self.key),
            }
        }
    }

    #[test]
    fn environment_insertion_uses_logarithmic_comparisons() {
        let mut entries = Vec::new();
        let mut comparisons = 0usize;
        let mut compare = |left: &[u16], right: &[u16]| {
            comparisons += 1;
            Ok(left.cmp(right))
        };
        for number in (0..1024).rev() {
            update_env(
                &mut entries,
                format!("KEY_{number:04}").into(),
                Some("x".into()),
                &mut compare,
            )
            .unwrap();
        }
        assert_eq!(entries.len(), 1024);
        assert!(comparisons < 12_000, "too many comparisons: {comparisons}");
    }

    #[test]
    fn non_ascii_environment_overrides_are_case_insensitive() {
        let block = build_env_block(
            vec![(OsString::from("äVAR"), Some(OsString::from("new")))],
            crate::platform::process::SyncEnvironment::Explicit(vec![(
                OsString::from("Ävar"),
                OsString::from("old"),
            )]),
        )
        .unwrap();
        let entries: Vec<String> = block
            .split(|unit| *unit == 0)
            .filter(|entry| !entry.is_empty())
            .map(String::from_utf16_lossy)
            .collect();
        assert_eq!(entries, ["äVAR=new"]);
    }

    #[test]
    fn empty_environment_block_has_double_nul_terminator() {
        let block = build_env_block(
            Vec::new(),
            crate::platform::process::SyncEnvironment::Explicit(Vec::new()),
        )
        .unwrap();
        assert_eq!(block, vec![0, 0]);
    }

    #[test]
    fn shell_command_round_trips_through_sanitized_spawn() {
        let output = std::env::temp_dir().join(format!(
            "running-process shell command {}.txt",
            std::process::id()
        ));
        let command_text = format!("> \"{}\" echo alpha beta ^& gamma", output.display());
        let mut command = crate::platform_win::shell_command(&command_text);

        let mut child = spawn_sync(
            &mut command,
            crate::platform::process::SpawnStdio::default(),
            crate::platform::process::SyncEnvironment::Inherit,
        )
        .expect("sanitized shell spawn");
        assert_eq!(child.wait().expect("wait for sanitized shell spawn"), 0);
        assert_eq!(
            std::fs::read_to_string(&output).expect("read shell output"),
            "alpha beta & gamma\r\n"
        );

        let _ = std::fs::remove_file(output);
    }

    #[test]
    fn reused_command_inherits_a_fresh_environment_after_explicit_spawn() {
        let key = format!("RUNNING_PROCESS_REUSE_ENV_{}", std::process::id());
        let _restore = EnvRestore {
            value: std::env::var_os(&key),
            key: key.clone(),
        };
        let output = std::env::temp_dir().join(format!(
            "running-process-reused-command-{}-{}.txt",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system clock")
                .as_nanos()
        ));
        let shell = std::env::var_os("COMSPEC")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|| std::path::PathBuf::from(r"C:\Windows\System32\cmd.exe"));
        let mut command = Command::new(shell);
        command
            .arg("/D")
            .arg("/C")
            .arg(format!("> \"{}\" echo %{}%", output.display(), key));

        std::env::remove_var(&key);
        let mut first = spawn_sync(
            &mut command,
            crate::platform::process::SpawnStdio::default(),
            crate::platform::process::SyncEnvironment::Explicit(vec![(
                OsString::from(&key),
                OsString::from("stale-value"),
            )]),
        )
        .expect("explicit spawn");
        assert_eq!(first.wait().expect("wait for explicit spawn"), 0);
        assert!(std::fs::read_to_string(&output)
            .expect("read explicit environment output")
            .contains("stale-value"));

        std::env::set_var(&key, "fresh-value");
        let mut second = spawn_sync(
            &mut command,
            crate::platform::process::SpawnStdio::default(),
            crate::platform::process::SyncEnvironment::Inherit,
        )
        .expect("inherited spawn");
        assert_eq!(second.wait().expect("wait for inherited spawn"), 0);
        assert!(std::fs::read_to_string(&output)
            .expect("read inherited environment output")
            .contains("fresh-value"));

        let _ = std::fs::remove_file(output);
    }
}
