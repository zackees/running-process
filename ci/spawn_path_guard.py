from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PYTHON_PRODUCTION_ROOT = ROOT / "src"
# Scan all Rust source under both crates/ and testbins/. The testbin
# scan exists specifically because issue #115 was a bare
# `Command::spawn` in testbins/src/bin/spawner.rs that survived the
# earlier sanitization round precisely because testbins weren't checked.
RUST_SOURCE_ROOTS = (ROOT / "crates", ROOT / "testbins")

# Wave 7 of #165: paths re-keyed within the merged `running-process`
# crate. Daemon/client/trampoline code that used to live in sibling
# crates now lives at `crates/running-process/src/{daemon,client,bin}/`.
ALLOWED_RUST_COMMAND_NEW = {
    # argv-to-stdio adapter constructs Command only to route immediately
    # through the existing sanitized contained spawn boundary (#1340).
    Path("crates/running-process/src/spawn.rs"),
    # APE launch planning: `platform::ape::command` / `tokio_command` only
    # construct the command (the planned loader with the image as its first
    # argument, or the program unchanged). Nothing is spawned there; callers
    # spawn through the sanitized layers.
    Path("crates/running-process-platform-internal/src/platform/ape.rs"),
    # APE launch recovery: these cfg(test) files start fixture images that the
    # kernel refuses (ENOEXEC), to prove the retry runs them through a loader
    # and leaves every other spawn error alone. Production spawns go through
    # the existing sanitized layers; nothing here is reachable outside tests.
    Path("crates/running-process-platform-internal/src/platform/ape_tests.rs"),
    Path("crates/running-process-platform-internal/src/platform_linux/ape_tests.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/ape_tests.rs"),
    # Caller-owned foreground execution intentionally preserves an unmodified
    # std::process::Command. Its fixtures construct fixed commands only to
    # prove that this explicit escape hatch adds no containment policy.
    Path("crates/running-process-platform-internal/src/foreground.rs"),
    # #1202: bounded same-user Task Scheduler COM host, using sanitized spawn_sync.
    Path("crates/running-process-platform-internal/src/platform_win/scheduler_launch.rs"),
    # #1202: the private scheduler helper receives an explicit launch payload
    # and routes target creation through the existing sanitized spawn_sync.
    Path("crates/running-process-platform-internal/src/platform/independent_spawn.rs"),
    # #1202: Linux scheduler boundary constructs only systemd-run/systemctl
    # commands, routed through spawn_sync's sanitized contained-child layer.
    Path("crates/running-process-platform-internal/src/platform_linux/scheduler_launch.rs"),
    # #969 liveness handles: the only way to observe a *dead* process is to
    # start one and let it exit, so these three files spawn a fixed shell
    # command (`/bin/sh -c "exit 0"`, `cmd.exe /C "exit 0"`) inside
    # `#[cfg(test)]`. Nothing here is reachable from production code: the
    # non-test surface of each file only inspects and signals processes the
    # caller already named, and never starts one.
    Path("crates/running-process-platform-internal/src/platform_linux/process_inspect.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/process_inspect.rs"),
    Path("crates/running-process-platform-internal/src/platform_win/process_inspect.rs"),
    # Phase 0 of #850: this is the sole blessed owner of the asynchronous
    # process primitive. Higher layers may call its typed operations but may
    # not construct a platform command themselves.
    Path("crates/running-process-platform-internal/src/lib.rs"),
    # Concrete process roots own the platform shell constructor selected by
    # the neutral daemon-launch facade.
    Path("crates/running-process-platform-internal/src/platform_linux.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos.rs"),
    Path("crates/running-process-platform-internal/src/platform_win.rs"),
    # macOS platform-boundary regression fixtures construct only fixed system
    # commands and route them through configure_command_for_owner.
    Path("crates/running-process-platform-internal/src/platform_macos_tests.rs"),
    # Linux platform coverage constructs fixed `/bin/true` commands solely to
    # execute the selected platform root's reviewed pre-exec configuration.
    Path("crates/running-process-platform-internal/src/tests/platform_linux_coverage.rs"),
    # The selected Windows sync-spawn boundary owns CreateProcessW. Its
    # reused-command regression constructs a Command and routes it through
    # that boundary twice; no higher-level caller bypass is introduced.
    Path("crates/running-process-platform-internal/src/platform_win/sync_spawn.rs"),
    # #648 `rpprobe dump --force`: invokes the external capture tools
    # (py-spy, gdb/lldb, ProcDump, gcore) against an unenrolled target.
    # These are the whole point of the subcommand — the cooperative path
    # needs the target to have enrolled, and this is for the one that did
    # not. Arguments are built by `crate::force` from a numeric pid and a
    # fixed tool name; no user string reaches the command line, and the
    # tool never elevates or changes ptrace_scope.
    Path("crates/running-process-probe-daemon/src/cli/commands.rs"),
    Path("crates/running-process/src/lib.rs"),
    Path("crates/running-process/src/containment.rs"),
    # Inline tests module for running-process lib root.
    Path("crates/running-process/src/tests.rs"),
    # #500 broker-owned bind. The unit regression constructs the current test
    # binary as a fixed child command and routes it through the sanitized
    # daemon-spawn boundary, proving a prepared listener survives real exec.
    # No user-controlled program or raw spawn enters this file.
    Path("crates/running-process/src/broker/broker_owned_bind/tests.rs"),
    # Phase 3 proxy-pump oracle (soldr#2365). These spawn the
    # `testbin-stdio-scripted` fixture directly — once through the pump and
    # once bare — so the two byte streams can be diffed for fidelity. There is
    # no daemon in the loop: the whole point is to exercise the raw stdio
    # bridge against a golden direct run, so it must NOT route through the
    # sanitized spawn layer that these tests exist to be independent of.
    Path("crates/running-process/src/broker/session_pump/tests.rs"),
    # Phase 3 session server (soldr#2365, slice 3b): its tests spawn the stdio
    # fixture directly for the oracle, same as the pump oracle above.
    Path("crates/running-process/src/broker/session_server/tests.rs"),
    # Phase 3 daemon compile-session handler (soldr#2365, slice 3c): its
    # daemon-direct tests spawn the stdio fixture directly for the oracle.
    Path("crates/running-process/src/daemon/compile_session/tests.rs"),
    # Phase 3 command carriage: `command_from_start` constructs the compiler
    # Command from the session's opening SessionStart frame, then spawns it
    # through the sanitized layer (spawn_contained_session). Building the Command
    # here (not spawning) is what needs the allowlist. Moved from
    # daemon/compile_session.rs to broker/session_takeover.rs (soldr#2365) so a
    # client-async consumer daemon can serve SESSION; the re-export shell at
    # daemon/compile_session.rs no longer constructs a Command.
    Path("crates/running-process/src/broker/session_takeover.rs"),
    Path("crates/running-process-py/src/lib.rs"),
    # Python-bindings containment mirror of core's containment.rs.
    Path("crates/running-process-py/src/containment.rs"),
    # Python-bindings inline test fixtures.
    Path("crates/running-process-py/src/tests/pty_process.rs"),
    # Client module (merged from `running-process-client`): auto-starts
    # the daemon process when connecting.
    Path("crates/running-process/src/client/client.rs"),
    # Daemon module (merged from `running-process-daemon`):
    # daemonize / shadow-copy / auto-start.
    # Process-spawn-bearing sub-files only — keep the allowlist narrow.
    Path("crates/running-process/src/daemon/handlers/spawn.rs"),
    Path("crates/running-process/src/daemon/platform/windows.rs"),
    Path("crates/running-process/src/daemon/shadow.rs"),
    # Per-user host identity on macOS via `ioreg -d2 -c
    # IOPlatformExpertDevice`. This runs before any broker pipe is bound
    # (the identity is an *input* to the pipe-name derivation), so it
    # cannot route through the broker's own spawn layer. The invocation
    # is a fixed-argument read-only system query with no user input,
    # parsed for the `IOPlatformUUID` line. Moved here from
    # `broker/lifecycle/sid.rs` by #973: the concrete platform tree is
    # where host mechanics belong, and the caller now asks the facade
    # for an identity rather than spawning anything itself.
    Path("crates/running-process-platform-internal/src/platform_macos/host.rs"),
    # systemd KillMode startup probe (Linux only): fixed-argument
    # read-only `systemctl show -p KillMode <unit>` query at daemon
    # startup, before any child is spawned, with no user input. See
    # `crates/running-process/src/systemd_killmode.rs` module docs.
    Path("crates/running-process/src/systemd_killmode.rs"),
    # Login autostart (#427, moved behind the platform facade by #973):
    # fixed-argument init-system installers reached only through
    # `runpm startup`/`unstartup`. The argv is crate-controlled constants
    # joined with the caller's identifier and a single path to the daemon
    # binary discovered from `std::env::current_exe()` — no user input
    # flows into it. These cannot route through the sanitized spawn layer:
    # `systemctl`/`launchctl`/`schtasks` are how the registration happens,
    # not processes this crate supervises. See module docs in each file.
    Path("crates/running-process-platform-internal/src/platform_linux/autostart.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/autostart.rs"),
    Path("crates/running-process-platform-internal/src/platform_win/autostart.rs"),
    # Broker backend launcher: constructs a reviewed Command only to
    # hand it to the sanitized `spawn_daemon` surface. The module owns
    # service-definition validation, canonical endpoint allocation, and
    # spawned process identity verification before registration.
    Path("crates/running-process/src/broker/server/backend_launcher.rs"),
    # Daemon trampoline binary (merged from `daemon-trampoline`):
    # reads sidecar JSON and spawns the target command.
    Path("crates/running-process/src/bin/trampoline.rs"),
    # Test-only watchdog crate (publish=false, dev-dep only) — invokes
    # procdump.exe via Command::new when the watchdog fires.
    Path("crates/test-watchdog/src/lib.rs"),
    # #637 symbolization worker supervisor: constructs a Command naming only
    # the sibling worker binary (or an operator-supplied override that must
    # already exist), then hands it straight to the sanitized
    # `running_process::spawn::spawn` surface with piped stdio. No user input
    # reaches the program path or the argument list — the capture travels on
    # stdin — and the child is deadline-bounded and killed if it overruns.
    Path("crates/running-process-probe-daemon/src/symbolication.rs"),
    # Testbins (test fixtures): builds Command values to hand to the
    # sanitized spawn surface (or, on Unix, to bare std::Command::spawn
    # because our sanitized spawn calls setpgid in the child, which
    # would break the test's killpg-based containment on macOS).
    Path("testbins/src/bin/spawner.rs"),
    Path("testbins/src/bin/dies_after_spawn.rs"),
    # Streaming-session fixture: starts only another checked-in testbin so
    # the test can model an inherited stdout/stderr writer after its direct
    # parent exits. It is not a production spawn path.
    Path("testbins/src/bin/session_pipe_holder.rs"),
    # #551 slice 6e: inject_via_env takes a `&mut Command` from the
    # caller and sets the LD_PRELOAD/DYLD_INSERT_LIBRARIES env var
    # on it before they spawn. The file itself never constructs a
    # Command — the lint trips on a doc-comment example (`Command::
    # new("my-target")` in the `///` rustdoc usage block) and on
    # inline `#[cfg(test)] mod tests` fixtures that construct
    # `/bin/true` for env-setting smoke tests. No production spawn
    # path runs through this module.
    Path("crates/running-process-probe/src/inject_unix.rs"),
    # Linux trace coverage owns fixed `/bin/sh` fixtures so it can attach the
    # native tracer to a real process and verify stdout/stderr/exit delivery.
    # The commands contain no user input and are bounded by the test timeout.
    Path("crates/running-process-platform-internal/src/tests/platform_linux_trace_coverage.rs"),
    # Linux platform coverage executes only fixed `/bin/true` and `/bin/sh`
    # fixtures after applying the selected platform configuration. The live
    # children prove pre-exec process-group, owner-death, and signal behavior;
    # no caller input reaches either command.
    Path("crates/running-process-platform-internal/src/tests/platform_linux_coverage.rs"),
    # #850 non-Tokio child backend: its unit tests re-execute only the test
    # binary itself as a fixed fixture to observe exit, kill and capture.
    # The production surface adopts children and never constructs one.
    Path("crates/running-process-platform-internal/src/std_child.rs"),
    # Fixed shell fixtures exercise the Python binding's real descendant-tree
    # discovery and bounded termination paths. No caller input reaches them.
    Path("crates/running-process-py/src/tests/process_tree.rs"),
    # Supervised services: `PollingFrameClient` builds the caller-declared
    # service command and launches it only through `spawn::spawn_daemon`,
    # the sanitized detached-daemon layer, under the per-service spawn lock.
    Path("crates/running-process/src/broker/backend_sdk/service.rs"),
}

ALLOWED_RUST_SPAWN = {
    # APE launch recovery: these cfg(test) files start fixture images that the
    # kernel refuses (ENOEXEC), to prove the retry runs them through a loader
    # and leaves every other spawn error alone. Production spawns go through
    # the existing sanitized layers; nothing here is reachable outside tests.
    Path("crates/running-process-platform-internal/src/platform/ape_tests.rs"),
    Path("crates/running-process-platform-internal/src/platform_linux/ape_tests.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/ape_tests.rs"),
    # Caller-owned foreground execution is the explicit native-command escape
    # hatch. The only raw spawn transfers the caller's existing Command as-is;
    # it does not introduce a second command-construction or containment path.
    Path("crates/running-process-platform-internal/src/foreground.rs"),
    # Output-shutdown regressions spawn only their own libtest executable
    # through the blessed SpawnSpec operation. These call sites are cfg(test):
    # one deliberately inherits a descendant-held pipe, the other occupies the
    # Windows blocking worker to prove queued-before-syscall cancellation.
    Path("crates/running-process/src/process_output_shutdown_tests.rs"),
    Path("crates/running-process-platform-internal/src/platform_win_output.rs"),
    # #969 liveness handles: the only way to observe a *dead* process is to
    # start one and let it exit, so these three files spawn a fixed shell
    # command (`/bin/sh -c "exit 0"`, `cmd.exe /C "exit 0"`) inside
    # `#[cfg(test)]`. Nothing here is reachable from production code: the
    # non-test surface of each file only inspects and signals processes the
    # caller already named, and never starts one.
    Path("crates/running-process-platform-internal/src/platform_linux/process_inspect.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/process_inspect.rs"),
    Path("crates/running-process-platform-internal/src/platform_win/process_inspect.rs"),
    # Phase 0 of #850: the internal platform crate is the canonical async
    # process boundary; its spawn call is the reviewed blessed operation.
    Path("crates/running-process-platform-internal/src/lib.rs"),
    # #887 owner-death regressions: the three `spawn()` calls in platform_win.rs
    # are inside `#[cfg(test)]` and start only fixed `cmd.exe /c <literal>`
    # scripts (`exit 7`, `exit 3`, `ping -n 6 127.0.0.1`) through
    # configure_compat_tokio_command, to prove a CREATE_SUSPENDED child is
    # contained and resumed. No caller input reaches them, and the non-test
    # surface of this file still never starts a process.
    Path("crates/running-process-platform-internal/src/platform_win.rs"),
    # macOS owner-death regressions deliberately spawn fixed system fixtures
    # through configure_command_for_owner to test the canonical boundary.
    # Production platform_macos.rs remains outside this spawn allowlist.
    Path("crates/running-process-platform-internal/src/platform_macos_tests.rs"),
    # Linux-only native-tracer regression fixtures. These are fixed `/bin/sh`
    # child processes used to exercise the ptrace boundary, not product spawn
    # paths; see the matching Command::new allowlist entry above.
    Path("crates/running-process-platform-internal/src/tests/platform_linux_trace_coverage.rs"),
    # Linux platform coverage executes only fixed `/bin/true` and `/bin/sh`
    # fixtures after applying the reviewed pre-exec and signal configuration.
    # No caller input reaches either command.
    Path("crates/running-process-platform-internal/src/tests/platform_linux_coverage.rs"),
    # #850 non-Tokio child backend: its unit tests re-execute only the test
    # binary itself as a fixed fixture to observe exit, kill and capture.
    # The production surface adopts children and never constructs one.
    Path("crates/running-process-platform-internal/src/std_child.rs"),
    # #850 Phase 2: the process-global runtime starts one Tokio actor task
    # per child. The actor owns the blessed PlatformChild and exposes only
    # typed lifecycle commands; this is the canonical async engine, not a
    # second raw process-spawn layer.
    Path("crates/running-process/src/process_runtime.rs"),
    # #850 slice 1: `Runtime::spawn` here starts a Tokio task that completes
    # one sync-adapter future on the process-global runtime. It never starts
    # a child process; NativeProcess spawning stays in the reviewed path.
    Path("crates/running-process/src/actor_runtime.rs"),
    # #850: `Runtime::spawn` here starts the Tokio task that owns one
    # NativeProcess child (and a post-exit capture-drain task). The child is
    # still spawned by NativeProcess::start through the reviewed path; these
    # tasks only observe, signal and publish the exit of a child already
    # adopted into PlatformStdChild.
    Path("crates/running-process/src/child_actor.rs"),
    # Public async process construction delegates only to the blessed typed
    # operation above and does not own a second platform spawn path.
    Path("crates/running-process/src/async_process.rs"),
    # #1013 Windows descendant lifecycle delivery: this is an in-process
    # thread that drains Job Object IOCP notifications and emits typed
    # Started/Exited events. It never starts a child process.
    Path("crates/running-process-platform-internal/src/platform_win_descendants.rs"),
    # #636 crash capture sampler: `thread::Builder::spawn` starts an
    # in-process thread that refreshes the preallocated, bounded all-thread
    # snapshot consumed by the native crash callback. It never starts a
    # child process, and the callback itself performs no thread creation.
    Path("crates/running-process-probe/src/crash/mod.rs"),
    # #636 durable crash spool watcher: `thread::Builder::spawn` starts an
    # in-process daemon worker that ingests already-written fixed-size crash
    # records. It never starts a child process.
    Path("crates/running-process-probe-daemon/src/crash_store.rs"),
    # Same crate, same reason: the crash-store tests use `thread::scope`
    # + `scope.spawn` to prove SQLite serializes concurrent writers. These
    # are in-process threads, not child processes. Listed separately
    # because the test module moved into its own file to satisfy the
    # per-file size guard, and this allowlist matches on path.
    Path("crates/running-process-probe-daemon/src/crash_store/tests.rs"),
    # #635 known-stack test: `thread::Builder::spawn` names the fixture
    # `blocked_marker`; this is an in-process thread, not a child process.
    Path("crates/running-process-probe/src/snapshot/mod.rs"),
    # Probe client worker (#633): `thread::Builder::spawn` starts a THREAD,
    # not a process. It exists precisely so `probe::install()` performs no
    # I/O on the calling thread.
    Path("crates/running-process/src/probe/worker.rs"),
    # rpprobed beacon acceptor (#631): `thread::Builder::spawn` starts a
    # THREAD, not a process — it answers beacon identity handshakes while
    # the main loop serves the control socket. Same rationale as the
    # broker-v2 binary entry below.
    Path("crates/running-process-probe-daemon/src/bin/rpprobed.rs"),
    # rpprobed HTTP surface (#642): `thread::Builder::spawn` starts a THREAD
    # hosting the tokio runtime that serves the browser UI and streams
    # artifacts. No child process is created. It runs on its own runtime so an
    # HTTP request storm cannot stall the blocking control-socket accept loop,
    # and vice versa.
    Path("crates/running-process-probe-daemon/src/http/mod.rs"),
    Path("crates/running-process/src/lib.rs"),
    Path("crates/running-process/src/containment.rs"),
    # Inline tests module for running-process lib root.
    Path("crates/running-process/src/tests.rs"),
    # Two-mode spawn surface: `spawn` (contained, sanitized handles, caller stdio)
    # and `spawn_daemon` (detached, NUL stdio, sanitized handles). See #110, #113.
    Path("crates/running-process/src/spawn.rs"),
    # Selected Unix platform boundary for `spawn`/`spawn_daemon`: drives bare
    # `Command::spawn()` after applying setpgid/setsid + fd hygiene
    # via `pre_exec`. Windows uses CreateProcessW directly.
    Path("crates/running-process-platform-internal/src/sync_spawn_group.rs"),
    # Native PTY process calls the backend trait's `spawn` method. The
    # backend implementations are reviewed separately below; this is not a
    # raw std::process::Command spawn site.
    Path("crates/running-process/src/pty/native_pty_process.rs"),
    # Phase 3 proxy-pump oracle (soldr#2365) — see the matching note in
    # ALLOWED_RUST_COMMAND_NEW. Spawns the stdio fixture directly (through the
    # pump and bare) to diff the two byte streams; deliberately independent of
    # the sanitized spawn layer, no daemon in the loop.
    Path("crates/running-process/src/broker/session_pump/tests.rs"),
    # Phase 3 session server (soldr#2365, slice 3b): its tests spawn the stdio
    # fixture directly for the oracle, same as the pump oracle above.
    Path("crates/running-process/src/broker/session_server/tests.rs"),
    # Phase 3 daemon compile-session handler (soldr#2365, slice 3c): its
    # daemon-direct tests spawn the stdio fixture directly for the oracle.
    Path("crates/running-process/src/daemon/compile_session/tests.rs"),
    # Phase 3 session server module — calls the sanitized
    # `ContainedProcessGroup::spawn` to launch the contained session child; the
    # actual spawn happens in that reviewed layer, not here.
    Path("crates/running-process/src/broker/session_server.rs"),
    # #941 launch control-socket workers: `std::thread::scope(…).spawn` starts
    # THREADS, not child processes. The spawned closure dequeues accept jobs
    # and calls into the reviewed HelloResponder; it never constructs a
    # Command or forks.
    Path("crates/running-process/src/broker/server/control_socket.rs"),
    # Control-socket coverage uses `thread::scope(...).spawn` to host bounded
    # local listeners while the test client performs real round trips. These
    # are in-process threads and never construct or launch an OS process.
    Path("crates/running-process/src/tests/control_socket_coverage.rs"),
    Path("crates/running-process-py/src/lib.rs"),
    # Python-bindings containment mirror of core's containment.rs.
    Path("crates/running-process-py/src/containment.rs"),
    # Python-bindings inline test fixtures.
    Path("crates/running-process-py/src/tests/pty_process.rs"),
    # Client module (merged from `running-process-client`): auto-starts
    # the daemon process when connecting, plus spawns daemon as
    # detached background process.
    Path("crates/running-process/src/client/client.rs"),
    # Daemon handlers (split from former handlers.rs into a module dir).
    # Only sub-files that contain genuine process spawn calls are allowlisted;
    # the remaining sub-files do not need to appear here.
    Path("crates/running-process/src/daemon/handlers/spawn.rs"),
    Path("crates/running-process/src/daemon/handlers/pty_sessions_handlers.rs"),
    Path("crates/running-process/src/daemon/handlers/pipe_sessions_handlers.rs"),
    # Session managers (split from former handlers monolith). Method calls
    # `state.pty_sessions.spawn(...)` / `state.pipe_sessions.spawn(...)` and
    # `PtySessions::spawn` / `PipeSessions::spawn` definitions trigger the
    # `.spawn(` regex; the underlying process spawn happens via the native
    # spawn layer in running-process.
    Path("crates/running-process/src/daemon/pty_sessions.rs"),
    Path("crates/running-process/src/daemon/pipe_sessions.rs"),
    # Coverage fixtures exercise those same reviewed session-manager surfaces.
    # They never construct a std::process::Command; the only `.spawn(...)`
    # calls dispatch through PipeSessionRegistry/PtySessionRegistry.
    Path("crates/running-process/src/tests/pty_sessions_coverage.rs"),
    Path("crates/running-process/src/tests/pipe_sessions_coverage.rs"),
    # Daemon server: autostart dispatch invokes the session-manager
    # `.spawn(...)` methods listed above.
    Path("crates/running-process/src/daemon/server.rs"),
    Path("crates/running-process/src/daemon/platform/windows.rs"),
    Path("crates/running-process/src/daemon/shadow.rs"),
    # Daemon trampoline binary (merged from `daemon-trampoline`):
    # reads sidecar JSON and spawns the target command.
    Path("crates/running-process/src/bin/trampoline.rs"),
    # Test-only watchdog crate: spawns procdump.exe with .output()
    # which is .spawn() + wait under the hood.
    Path("crates/test-watchdog/src/lib.rs"),
    # Broker janitor (#1402): `thread::Builder::spawn` starts a THREAD that
    # runs the in-process janitor passes. No child process is created.
    Path("crates/running-process/src/broker/janitor_schedule.rs"),
    # Broker endpoint probe: `thread::Builder::spawn` (a thread, not a
    # process) hosting the blocking local-socket connect so the probe
    # deadline can bound it — interprocess::Stream::connect has no
    # portable timeout and can hang in connect(2) on macOS (#399).
    Path("crates/running-process/src/broker/backend_lifecycle/probe.rs"),
    # Sync IPC client connect deadline (#590 cluster B): `thread::Builder
    # ::spawn` (a thread, not a process) hosting the blocking local-socket
    # connect so `connect_with_timeout` can bound it — same rationale as
    # backend_lifecycle/probe.rs above. No process spawn happens here.
    Path("crates/running-process/src/client/deadline_io.rs"),
    # Fail-fast connect watchdog (#894): `thread::Builder::spawn` (a thread,
    # not a process) is the out-of-band wall-clock backstop that aborts the
    # process if a bounded connect attempt neither disarms nor exits within a
    # hard cap. No child process is created — same rationale as the connect
    # deadline threads above.
    Path("crates/running-process/src/broker/connect_watchdog.rs"),
    # Broker-v2 binary accept loop: per-connection `thread::Builder::spawn`
    # (a thread, not a process) to handle Hello negotiation under a
    # MAX_INFLIGHT_HANDLERS cap. The thread reads framed bytes from an
    # already-accepted local socket — no process spawn happens. Allowlisted
    # for the same reason as backend_lifecycle/probe.rs above.
    Path("crates/running-process/src/bin/running-process-broker-v2.rs"),
    # #539 slice 2: Windows Job Object IOCP pump uses
    # `thread::Builder::spawn` (a thread, not a process) to drain
    # JOB_OBJECT_MSG_* notifications and forward descendant-lifecycle
    # observer events. No process spawn happens here — same rationale as
    # the broker thread-spawn allowlist entries above.
    Path("crates/running-process/src/windows.rs"),
    # #539: platform-native descendant pumps use `thread::Builder::spawn`
    # (a thread, not a process) to collect no-admin child-tree lifecycle
    # facts and send them to the neutral facade. Same rationale as the IOCP
    # pump entry above.
    Path("crates/running-process-platform-internal/src/platform_linux_descendants.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos_descendants.rs"),
    # #539/#1015: these are dedicated in-process OS event-pump threads.
    # The Windows IOCP pump drains Job Object notifications; the Linux
    # ptrace supervisor owns both launch and every wait/continue operation so
    # PTRACE_TRACEME remains attached to the same Linux task. The watch writer
    # performs bounded artifact I/O away from stopped tracees.
    Path("crates/running-process-platform-internal/src/platform_win_descendants.rs"),
    Path("crates/running-process-platform-internal/src/platform_linux_trace.rs"),
    Path("crates/running-process/src/observer/process_watch.rs"),
    # Testbins: bare std::Command::spawn on Unix only (see comment in
    # testbins/src/bin/spawner.rs — sanitized spawn isn't usable there
    # because of the setpgid-vs-killpg interaction the containment test
    # relies on).
    Path("testbins/src/bin/spawner.rs"),
    # See the matching streaming-session fixture entry above.
    Path("testbins/src/bin/session_pipe_holder.rs"),
    # See the matching fixed-fixture entry in ALLOWED_RUST_COMMAND_NEW.
    Path("crates/running-process-py/src/tests/process_tree.rs"),
    # #551 slice 6e: see comment in ALLOWED_RUST_COMMAND_NEW. The
    # `.spawn()` hit is the rustdoc usage example, not production.
    Path("crates/running-process-probe/src/inject_unix.rs"),
    # Supervised services: `thread::Builder::spawn` (threads, not processes)
    # for the accept loop, per-connection readers, and the client supervisor
    # and reply reader. The one process launch goes through
    # `spawn::spawn_daemon` (see ALLOWED_RUST_COMMAND_NEW).
    Path("crates/running-process/src/broker/backend_sdk/service.rs"),
}

ALLOWED_PORTABLE_PTY = {
    # The selected Unix PTY implementations are the only production owners of
    # the concrete portable-pty backend. Shared callers use facade-owned traits.
    Path("crates/running-process-platform-internal/src/platform_linux/terminal.rs"),
    Path("crates/running-process-platform-internal/src/platform_macos/terminal.rs"),
    # #970 follow-up: these two files expose only the deprecated 4.x
    # compatibility alias/helpers that downstream consumers already imported.
    # PTY construction and spawning remain owned by the selected concrete
    # terminal implementations above; remove these entries with the 5.0 API.
    Path("crates/running-process-platform-internal/src/lib.rs"),
    Path("crates/running-process/src/pty/mod.rs"),
}

# `ChildStdin::from` / `ChildStdout::from` / `ChildStderr::from` consumes a
# raw OS handle. Rust's `ChildPipe::read`/`write` on Windows uses
# `alertable_io_internal` (overlapped I/O + alertable `SleepEx`); pairing
# that against a synchronous handle silently drops every write after the
# first — exactly issue #115. The typed `OverlappedHandle::into_child_*`
# wrappers in the selected Windows sync-spawn boundary are the ONLY approved
# way to do this
# conversion, and they bake in the FILE_FLAG_OVERLAPPED guarantee.
ALLOWED_RUST_CHILD_PIPE_FROM = {
    Path("crates/running-process-platform-internal/src/platform_win/sync_spawn.rs"),
}

# `CreatePipe` is allowed only for the ConPTY passthrough host/child pipe
# plumbing. Those handles are owned directly by the PTY backend and are not
# wrapped in Rust `ChildStd*`, so they do not trigger the #115 mismatch this
# guard blocks everywhere else.
ALLOWED_RUST_CREATE_PIPE = {
    Path(
        "crates/running-process-platform-internal/src/platform_win/terminal/"
        "conpty_passthrough/pipes.rs"
    ),
}

ALLOWED_PYTHON_POPEN = {
    Path("src/running_process/cli.py"),
    # Daemon spawner: subprocess.Popen to launch the trampoline binary
    Path("src/running_process/daemon.py"),
}


def _iter_files(root: Path, suffix: str) -> list[Path]:
    return sorted(path for path in root.rglob(f"*{suffix}") if path.is_file())


def _relative(path: Path) -> Path:
    return path.relative_to(ROOT)


def _find_matches(path: Path, pattern: re.Pattern[str]) -> list[int]:
    lines: list[int] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if pattern.search(line):
            lines.append(line_number)
    return lines


def _format_hits(path: Path, lines: list[int], message: str) -> list[str]:
    rel = _relative(path)
    return [f"{rel}:{line}: {message}" for line in lines]


def check_python_spawn_sites() -> list[str]:
    failures: list[str] = []
    popen_pattern = re.compile(r"\bsubprocess\.Popen\s*\(")
    for path in _iter_files(PYTHON_PRODUCTION_ROOT, ".py"):
        hits = _find_matches(path, popen_pattern)
        if hits and _relative(path) not in ALLOWED_PYTHON_POPEN:
            failures.extend(
                _format_hits(
                    path,
                    hits,
                    "raw subprocess.Popen in production code bypasses native lifecycle enforcement",
                )
            )
    return failures


def check_rust_spawn_sites() -> list[str]:
    failures: list[str] = []
    command_new_pattern = re.compile(r"\bCommand::new\s*\(")
    spawn_pattern = re.compile(r"\.spawn\s*\(")
    portable_pty_pattern = re.compile(r"\bportable_pty\b")
    # Banned outright across the workspace: CreatePipe creates
    # synchronous-only anonymous pipes. Wrapping the parent end in a Rust
    # ChildStd* (whose read uses alertable_io_internal / overlapped I/O)
    # silently drops every write after the first. Use the typed
    # selected Windows sync-spawn boundary's `create_pipe_pair` helper instead.
    # See issue #115.
    create_pipe_pattern = re.compile(r"\bCreatePipe\s*\(")
    # Bypass detector for the typed-pipe API: only the typed
    # selected Windows sync-spawn boundary's `OverlappedHandle::into_child_*`
    # wrappers
    # should construct a `ChildStd*` from a raw handle.
    child_pipe_from_pattern = re.compile(r"\bChild(?:Stdin|Stdout|Stderr)::from\s*\(")

    for root in RUST_SOURCE_ROOTS:
        if not root.exists():
            continue
        for path in _iter_files(root, ".rs"):
            rel = _relative(path)
            if "src" not in rel.parts:
                continue

            command_new_hits = _find_matches(path, command_new_pattern)
            if command_new_hits and rel not in ALLOWED_RUST_COMMAND_NEW:
                failures.extend(
                    _format_hits(
                        path,
                        command_new_hits,
                        (
                            "Command::new outside the native spawn layer "
                            "requires review and allowlisting"
                        ),
                    )
                )

            spawn_hits = _find_matches(path, spawn_pattern)
            if spawn_hits and rel not in ALLOWED_RUST_SPAWN:
                failures.extend(
                    _format_hits(
                        path,
                        spawn_hits,
                        "spawn() outside the native spawn layer requires review and allowlisting",
                    )
                )

            portable_pty_hits = _find_matches(path, portable_pty_pattern)
            if portable_pty_hits and rel not in ALLOWED_PORTABLE_PTY:
                failures.extend(
                    _format_hits(
                        path,
                        portable_pty_hits,
                        (
                            "portable_pty usage outside the PTY native layer "
                            "requires review and allowlisting"
                        ),
                    )
                )

            # CreatePipe is banned workspace-wide except the ConPTY passthrough
            # helper allowlisted above. `create_pipe_pair` in
            # selected Windows sync-spawn boundary uses CreateNamedPipeW +
            # CreateFileW instead
            # and is the only sanctioned construction for Rust ChildStd* pipes.
            create_pipe_hits = _find_matches(path, create_pipe_pattern)
            if create_pipe_hits and rel not in ALLOWED_RUST_CREATE_PIPE:
                failures.extend(
                    _format_hits(
                        path,
                        create_pipe_hits,
                        (
                            "CreatePipe is banned: it returns sync-only handles "
                            "incompatible with Rust's ChildStd* reader; use "
                            "create_pipe_pair in the Windows sync-spawn boundary. See #115."
                        ),
                    )
                )

            child_pipe_from_hits = _find_matches(path, child_pipe_from_pattern)
            if child_pipe_from_hits and rel not in ALLOWED_RUST_CHILD_PIPE_FROM:
                failures.extend(
                    _format_hits(
                        path,
                        child_pipe_from_hits,
                        (
                            "ChildStd* construction from a raw handle bypasses the "
                            "typed OverlappedHandle API; route through "
                            "OverlappedHandle::into_child_* in the Windows sync-spawn boundary. "
                            "See #115."
                        ),
                    )
                )

    return failures


def main() -> int:
    failures = [
        *check_python_spawn_sites(),
        *check_rust_spawn_sites(),
    ]
    if not failures:
        print("spawn-path guard passed")
        return 0

    print("spawn-path guard failed:")
    for failure in failures:
        print(f"  {failure}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
