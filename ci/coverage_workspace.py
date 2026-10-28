"""Prepare retained, owned inputs for a future isolated coverage runner.

Coverage execution and report publication are intentionally not wired here;
callers must still validate nested tool routing and report source mapping.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import tomllib

from ci.coverage_snapshot import snapshot_source


@dataclass(frozen=True)
class CoverageWorkspace:
    root: Path
    evidence: Path
    python: Path
    env: dict[str, str]


class CoverageStageError(RuntimeError):
    """A staged command failed; its log and exit status remain available."""

    def __init__(
        self, name: str, returncode: int, log: Path, *, cleanup_unverified: bool = False
    ) -> None:
        self.returncode = returncode
        self.log = log
        self.cleanup_unverified = cleanup_unverified
        detail = "; detached descendants not verified" if cleanup_unverified else ""
        super().__init__(f"coverage {name} failed ({returncode}); evidence: {log}{detail}")


def _stop_owned_group(process: subprocess.Popen[bytes]) -> bool:
    """Stop only the child's group while its leader PID is still retained."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except OSError:
            pass
        if sig == signal.SIGTERM:
            time.sleep(1)
    try:
        process.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True


def _run_stage(name: str, command: list[str], root: Path, env: dict[str, str]) -> None:
    """Wait for a stage and stop its owned process group on interruption.

    Detached descendants cannot be proven stopped here and are reported as
    unverified. This helper does not signal any process outside its group.
    """
    if sys.platform != "linux" or threading.current_thread() is not threading.main_thread():
        raise RuntimeError("coverage stage supervision requires the Linux main thread")
    log = root.parent / f"{name}.log"
    interrupted: list[int] = []
    signals = {signal.SIGINT, signal.SIGTERM}
    process: subprocess.Popen[bytes] | None = None
    reaped = False
    cleanup_attempted = False

    def request_stop(signum: int, _frame: object) -> None:
        if not interrupted:
            interrupted.append(signum)

    previous = {sig: signal.getsignal(sig) for sig in signals}
    for sig in previous:
        signal.signal(sig, request_stop)
    try:
        with log.open("xb") as stream:
            process = subprocess.Popen(
                command,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            while True:
                if interrupted:
                    cleanup_attempted = True
                    reaped = _stop_owned_group(process)
                    raise CoverageStageError(name, -interrupted[0], log, cleanup_unverified=True)
                if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                    # Block delivery while deciding whether to reap. If a
                    # cancellation arrives at completion, report uncertainty
                    # rather than signal a group after releasing the PID.
                    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
                    try:
                        pending = signal.sigpending() & signals
                        if pending and not interrupted:
                            interrupted.append(signal.sigwait(pending))
                        if not interrupted:
                            result = process.wait()
                            reaped = True
                            pending = signal.sigpending() & signals
                            if pending:
                                interrupted.append(signal.sigwait(pending))
                    finally:
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                    if interrupted:
                        if not reaped:
                            continue
                        raise CoverageStageError(
                            name, -interrupted[0], log, cleanup_unverified=True
                        )
                    break
                time.sleep(0.1)
        if result:
            raise CoverageStageError(name, result, log)
    except BaseException as exc:
        # ChildProcessError means another reaper released the PID, so its
        # process group can no longer be signaled safely by numeric identity.
        if (
            process is not None
            and not reaped
            and not cleanup_attempted
            and not isinstance(exc, ChildProcessError)
        ):
            reaped = _stop_owned_group(process)
        if isinstance(exc, OSError):
            raise CoverageStageError(
                name, 127 if process is None else 1, log, cleanup_unverified=process is not None
            ) from exc
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


_KNOWN_LINT_CONFIGS = frozenset(
    {
        Path("lints/running-process-env-literal/.cargo/config.toml"),
        Path("lints/running-process-platform-boundary/.cargo/config.toml"),
    }
)


def _is_known_lint_config(root: Path, config: Path) -> bool:
    if config.relative_to(root) not in _KNOWN_LINT_CONFIGS:
        return False
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False
    return data == {"target": {"cfg(all())": {"linker": "dylint-link"}}}


def _reject_unverified_cargo_config(root: Path) -> None:
    # Cargo reads configs from cwd ancestors and from nested working dirs.
    # Preserve only the repository's known, path-free lint linker settings.
    directories = [root, *root.parents]
    directories.extend(path.parent for path in root.rglob(".cargo") if path.is_dir())
    for directory in directories:
        for name in ("config", "config.toml"):
            config = directory / ".cargo" / name
            if not config.exists():
                continue
            if directory.is_relative_to(root) and _is_known_lint_config(root, config):
                continue
            raise RuntimeError(f"isolated coverage cannot yet validate Cargo config: {config}")
    for directory in root.parents:
        if not _trusted_cargo_ancestor(directory):
            raise RuntimeError(f"untrusted Cargo config ancestor: {directory}")


def _trusted_cargo_ancestor(directory: Path) -> bool:
    info = directory.stat()
    return info.st_uid in {0, os.geteuid()} and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def prepare_coverage_workspace(source: Path, evidence_parent: Path) -> CoverageWorkspace:
    """Stage actual source, a fresh dependency environment and owned Soldr shims.

    Evidence must be under trusted non-writable ancestors, not a shared /tmp.
    Failed work remains in its unique private evidence directory. The caller
    must run tests and publish reports separately; nothing is removed here.
    """
    soldr = shutil.which("soldr")
    uv = shutil.which("uv")
    if soldr is None or uv is None:
        raise RuntimeError("isolated coverage needs both soldr and uv on PATH")
    soldr = str(Path(soldr).resolve(strict=True))
    uv = str(Path(uv).resolve(strict=True))
    root = snapshot_source(source, evidence_parent)
    evidence = root.parent
    virtualenv = root / ".venv"
    shim_dir = evidence / "soldr-shims"
    env = os.environ.copy()
    conflicts = [
        key
        for key in (
            "RUSTFLAGS",
            "RUSTDOCFLAGS",
            "CARGO_ENCODED_RUSTFLAGS",
            "RUSTC_WORKSPACE_WRAPPER",
        )
        if env.get(key)
    ]
    if conflicts:
        raise RuntimeError(
            f"isolated coverage cannot yet preserve {', '.join(conflicts)}; evidence: {evidence}"
        )
    try:
        _reject_unverified_cargo_config(root)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(f"{exc}; evidence: {evidence}") from exc
    # No inherited tool configuration or writable cache path may redirect the
    # isolated run into a caller's environment. The private directories are
    # retained with the rest of this run's evidence.
    prefixes = ("CARGO_", "RUST", "SOLDR_", "ZCCACHE_", "SCCACHE_", "UV_", "LLVM_")
    for key in list(env):
        if (
            key.startswith(prefixes)
            or key.startswith("__CARGO_LLVM_COV_")
            or key in {"CARGO", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "IN_RUNNING_PROCESS"}
        ):
            env.pop(key, None)
    private_paths = {
        "HOME": evidence / "home",
        "XDG_CACHE_HOME": evidence / "xdg-cache",
        "XDG_CONFIG_HOME": evidence / "xdg-config",
        "XDG_DATA_HOME": evidence / "xdg-data",
        "XDG_STATE_HOME": evidence / "xdg-state",
        "XDG_RUNTIME_DIR": evidence / "runtime",
        "TMPDIR": evidence / "tmp",
        "CARGO_HOME": evidence / "cargo-home",
        "RUSTUP_HOME": evidence / "rustup-home",
        "SOLDR_CACHE_DIR": evidence / "soldr-cache",
        "UV_CACHE_DIR": evidence / "uv-cache",
    }
    for key, path in private_paths.items():
        path.mkdir(mode=0o700)
        env[key] = str(path)
    env["TMP"] = env["TMPDIR"]
    env["TEMP"] = env["TMPDIR"]
    env["UV_PROJECT_ENVIRONMENT"] = str(virtualenv)
    # Dependency staging must not unexpectedly build native projects.
    env["UV_NO_BUILD"] = "1"
    env["CARGO_TARGET_DIR"] = str(root / "target")
    env["ZCCACHE_DISABLE"] = "1"
    _run_stage(
        "soldr-shims",
        [soldr, "toolchain", "link", "--shim-dir", str(shim_dir)],
        root,
        env,
    )
    env["PATH"] = os.pathsep.join((str(shim_dir), str(Path(soldr).parent), env.get("PATH", "")))
    _run_stage(
        "dependencies",
        [uv, "sync", "--locked", "--no-install-project", "--python", sys.executable],
        root,
        env,
    )
    python = virtualenv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        raise RuntimeError(f"coverage dependency environment has no Python; evidence: {evidence}")
    return CoverageWorkspace(root=root, evidence=evidence, python=python, env=env)
