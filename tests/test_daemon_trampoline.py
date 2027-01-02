"""Tests for the daemon trampoline binary and Python daemon helpers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _trampoline_binary() -> Path:
    """Return the path to the trampoline binary, preferring target/debug."""
    ext = ".exe" if sys.platform == "win32" else ""
    candidates = [
        ROOT / "target" / "debug" / f"daemon-trampoline{ext}",
        ROOT / "src" / "running_process" / "assets" / f"daemon-trampoline{ext}",
    ]
    for c in candidates:
        if not c.exists():
            continue
        try:
            # Probe that the binary actually executes on this platform: a
            # mounted target/ dir can hold a foreign-libc ELF (e.g. glibc
            # binary exec'd in a musl container fails ENOENT on its
            # interpreter).
            subprocess.run([str(c)], capture_output=True, timeout=30, check=False)
        except OSError:
            continue
        return c
    raise unittest.SkipTest(
        "daemon-trampoline binary not built; run `cargo build --bin daemon-trampoline`"
    )


class TestTrampolineBinary(unittest.TestCase):
    """Test the daemon-trampoline Rust binary directly."""

    def setUp(self) -> None:
        self.trampoline = _trampoline_binary()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="trampoline-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _setup_trampoline(self, name: str, sidecar: dict) -> Path:
        """Copy trampoline to tmpdir with a custom name and write its sidecar."""
        ext = ".exe" if sys.platform == "win32" else ""
        dest = self.tmpdir / f"{name}{ext}"
        shutil.copy2(self.trampoline, dest)
        sidecar_path = self.tmpdir / f"{name}.daemon.json"
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        return dest

    def test_trampoline_runs_command(self) -> None:
        """Trampoline reads sidecar and executes the command."""
        exe = self._setup_trampoline(
            "test-daemon",
            {
                "command": sys.executable,
                "args": ["-c", "print('trampoline-ok')"],
            },
        )
        result = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("trampoline-ok", result.stdout)

    def test_trampoline_sets_env(self) -> None:
        """Trampoline passes sidecar env to the child (env_clear mode)."""
        # Provide a complete env with PATH so the child can find python
        child_env = {"TEST_DAEMON_VAR": "hello123"}
        # On Windows, need SystemRoot for python to work; on Unix need PATH
        if sys.platform == "win32":
            child_env["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
            child_env["PATH"] = os.environ.get("PATH", "")
        else:
            child_env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")

        exe = self._setup_trampoline(
            "test-env-daemon",
            {
                "command": sys.executable,
                "args": ["-c", "import os; print(os.environ.get('TEST_DAEMON_VAR', 'MISSING'))"],
                "env": child_env,
            },
        )
        result = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("hello123", result.stdout)

    def test_trampoline_sets_cwd(self) -> None:
        """Trampoline sets working directory from sidecar."""
        cwd_dir = self.tmpdir / "workdir"
        cwd_dir.mkdir()
        exe = self._setup_trampoline(
            "test-cwd-daemon",
            {
                "command": sys.executable,
                "args": ["-c", "import os; print(os.getcwd())"],
                "cwd": str(cwd_dir),
            },
        )
        result = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        # Normalize paths for comparison (resolve symlinks, case)
        actual = Path(result.stdout.strip()).resolve()
        expected = cwd_dir.resolve()
        self.assertEqual(actual, expected)

    def test_trampoline_inherits_env_when_no_sidecar_env(self) -> None:
        """When sidecar has no env key, trampoline inherits parent env."""
        exe = self._setup_trampoline(
            "test-inherit-daemon",
            {
                "command": sys.executable,
                "args": ["-c", "import os; print(os.environ.get('PATH', 'NO_PATH'))"],
            },
        )
        result = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("NO_PATH", result.stdout)

    def test_trampoline_propagates_exit_code(self) -> None:
        """Trampoline exits with child's exit code."""
        exe = self._setup_trampoline(
            "test-exit-daemon",
            {
                "command": sys.executable,
                "args": ["-c", "import sys; sys.exit(42)"],
            },
        )
        result = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 42)

    def test_trampoline_missing_sidecar(self) -> None:
        """Trampoline reports error when sidecar is missing."""
        ext = ".exe" if sys.platform == "win32" else ""
        dest = self.tmpdir / f"no-sidecar{ext}"
        shutil.copy2(self.trampoline, dest)
        # Do NOT write a sidecar
        result = subprocess.run(
            [str(dest)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("daemon-trampoline:", result.stderr)


class TestDaemonHelpers(unittest.TestCase):
    """Test the Python daemon helper functions."""

    def test_trampoline_available_is_a_non_raising_capability_probe(self) -> None:
        from running_process import daemon

        with mock.patch.object(
            daemon,
            "_bundled_trampoline_path",
            return_value=Path("missing-daemon-trampoline"),
        ):
            self.assertFalse(daemon.trampoline_available())

        with tempfile.NamedTemporaryFile() as trampoline:
            with mock.patch.object(
                daemon,
                "_bundled_trampoline_path",
                return_value=Path(trampoline.name),
            ):
                self.assertTrue(daemon.trampoline_available())

        with mock.patch.object(
            daemon,
            "_bundled_trampoline_path",
            side_effect=PermissionError("access denied"),
        ):
            self.assertFalse(daemon.trampoline_available())

    def test_posix_process_state_parses_proc_stat(self) -> None:
        from running_process import daemon

        with (
            mock.patch.object(daemon.sys, "platform", "linux"),
            mock.patch.object(
                daemon.Path,
                "read_text",
                return_value="1234 (daemon name) Z 1 2 3 4 5\n",
            ),
        ):
            self.assertEqual(daemon._posix_process_state(1234), "Z")

    def test_daemon_handle_treats_posix_zombie_as_not_running(self) -> None:
        from running_process import daemon

        handle = daemon.DaemonHandle(
            pid=1234,
            name="test-daemon",
            runtime_dir=Path("."),
            log_path=None,
        )
        with (
            mock.patch.object(daemon.sys, "platform", "linux"),
            mock.patch.object(daemon, "_posix_child_running", return_value=None),
            mock.patch.object(daemon.os, "kill", return_value=None),
            mock.patch.object(daemon, "_posix_process_state", return_value="Z"),
        ):
            self.assertFalse(handle.is_running())

    def test_posix_ps_process_state_parses_ps_output(self) -> None:
        from running_process import daemon

        completed = subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout="Z+\n",
            stderr="",
        )
        with (
            mock.patch.object(daemon.sys, "platform", "darwin"),
            mock.patch.object(daemon.subprocess, "run", return_value=completed),
        ):
            self.assertEqual(daemon._posix_ps_process_state(1234), "Z")

    def test_daemon_handle_uses_waitpid_for_reaped_posix_child(self) -> None:
        from running_process import daemon

        handle = daemon.DaemonHandle(
            pid=1234,
            name="test-daemon",
            runtime_dir=Path("."),
            log_path=None,
        )
        with (
            mock.patch.object(daemon.sys, "platform", "darwin"),
            mock.patch.object(daemon, "_posix_child_running", return_value=False),
        ):
            self.assertFalse(handle.is_running())

    def test_daemon_handle_falls_back_to_ps_zombie_state_when_needed(self) -> None:
        from running_process import daemon

        handle = daemon.DaemonHandle(
            pid=1234,
            name="test-daemon",
            runtime_dir=Path("."),
            log_path=None,
        )
        with (
            mock.patch.object(daemon.sys, "platform", "darwin"),
            mock.patch.object(daemon, "_posix_child_running", return_value=None),
            mock.patch.object(daemon.os, "kill", return_value=None),
            mock.patch.object(daemon, "_posix_process_state", return_value=None),
            mock.patch.object(daemon, "_posix_ps_process_state", return_value="Z"),
        ):
            self.assertFalse(handle.is_running())

    def test_write_sidecar_basic(self) -> None:
        from running_process.daemon import cleanup_runtime, write_sidecar

        name = "test-sidecar-write"
        try:
            path = write_sidecar(
                name,
                command="/usr/bin/echo",
                args=["hello"],
                cwd="/tmp",
                env={"FOO": "bar"},
            )
            self.assertTrue(path.exists())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["command"], "/usr/bin/echo")
            self.assertEqual(data["args"], ["hello"])
            self.assertEqual(data["cwd"], "/tmp")
            self.assertEqual(data["env"]["FOO"], "bar")
        finally:
            cleanup_runtime(name)

    def test_write_sidecar_minimal(self) -> None:
        from running_process.daemon import cleanup_runtime, write_sidecar

        name = "test-sidecar-minimal"
        try:
            path = write_sidecar(name, command="echo")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["command"], "echo")
            self.assertNotIn("args", data)
            self.assertNotIn("cwd", data)
            self.assertNotIn("env", data)
        finally:
            cleanup_runtime(name)

    def test_write_sidecar_gc_metadata(self) -> None:
        from running_process.daemon import cleanup_runtime, write_sidecar

        name = "test-sidecar-gc-metadata"
        try:
            path = write_sidecar(
                name,
                command="echo",
                spawned_at_unix_ms=1234,
                last_seen_unix_ms=5678,
            )
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["spawned_at_unix_ms"], 1234)
            self.assertEqual(data["last_seen_unix_ms"], 5678)
        finally:
            cleanup_runtime(name)

    def test_runtime_dir_creates_path(self) -> None:
        from running_process.daemon import cleanup_runtime, runtime_dir

        name = "test-runtime-dir-create"
        try:
            d = runtime_dir(name)
            self.assertTrue(d.exists())
            self.assertTrue(d.is_dir())
            self.assertEqual(d.name, name)
        finally:
            cleanup_runtime(name)

    def test_cleanup_runtime(self) -> None:
        from running_process.daemon import cleanup_runtime, runtime_dir

        name = "test-cleanup"
        d = runtime_dir(name)
        self.assertTrue(d.exists())
        cleanup_runtime(name)
        self.assertFalse(d.exists())


class TestSharedTrampoline(unittest.TestCase):
    """Several package versions share one per-user trampoline folder (#1425)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="shared-trampoline-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmpdir = Path(tmp.name)
        # Never touch the real per-user folder, on any platform.
        env = mock.patch.dict(
            os.environ,
            {name: str(self.tmpdir) for name in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME")},
        )
        env.start()
        self.addCleanup(env.stop)

    def _package(self, label: str, content: bytes) -> Path:
        """Write one package version's bundled trampoline."""
        bundled = self.tmpdir / f"package-{label}"
        bundled.write_bytes(content)
        bundled.chmod(0o755)
        return bundled

    def _start_daemon(self, bundled: Path, name: str) -> subprocess.Popen[bytes]:
        """Start a daemon that runs until its stdin closes."""
        from running_process import daemon

        daemon.write_sidecar(
            name,
            command=sys.executable,
            args=["-c", "import sys; print('up', flush=True); sys.stdin.read()"],
        )
        with mock.patch.object(daemon, "_bundled_trampoline_path", return_value=bundled):
            exe = daemon.hard_link_trampoline(name)
        proc = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(proc.communicate, timeout=30)
        assert proc.stdout is not None
        self.assertEqual(proc.stdout.readline().strip(), b"up")
        return proc

    @unittest.skipIf(sys.platform == "darwin", "a padded Mach-O cannot be re-signed")
    def test_second_version_starts_while_first_version_runs(self) -> None:
        from running_process import daemon

        original = _trampoline_binary().read_bytes()
        first = self._start_daemon(self._package("a", original), "daemon-a")
        # Trailing bytes change the size and content, but not what it does.
        second = self._start_daemon(self._package("b", original + b"version b"), "daemon-b")

        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())
        contents = {path.read_bytes() for path in daemon.assets_dir().iterdir()}
        self.assertEqual(contents, {original, original + b"version b"})

    @unittest.skipIf(sys.platform == "darwin", "signing rewrites the copied file")
    def test_same_size_versions_and_old_path_are_kept_apart(self) -> None:
        from running_process import daemon

        ext = ".exe" if sys.platform == "win32" else ""
        # The path used by package versions before #1425.
        old_path = daemon.assets_dir() / f"daemon-trampoline{ext}"
        old_path.write_bytes(b"version 0")
        for content in (b"version 1", b"version 2"):
            bundled = self._package(content.decode(), content)
            with mock.patch.object(daemon, "_bundled_trampoline_path", return_value=bundled):
                self.assertEqual(daemon.trampoline_source_path().read_bytes(), content)
        self.assertEqual(old_path.read_bytes(), b"version 0")

    @unittest.skipIf(sys.platform == "darwin", "signing rewrites the copied file")
    def test_concurrent_first_starts_never_see_a_partial_file(self) -> None:
        from running_process import daemon

        content = b"first half, second half"
        bundled = self._package("a", content)
        half_written, second_began, first_checked = (threading.Event() for _ in range(3))

        def slow_copyfile(source: Path, dest: Path, **_: object) -> Path:
            """Overlap the two copies: the second begins in the middle of the first."""
            with open(dest, "wb") as out:
                if not half_written.is_set():
                    out.write(content[:11])
                    out.flush()
                    half_written.set()
                    self.assertTrue(second_began.wait(timeout=10))
                    out.write(content[11:])
                else:
                    second_began.set()
                    self.assertTrue(first_checked.wait(timeout=10))
                    out.write(content)
            return dest

        def first_start() -> bytes:
            try:
                return daemon.trampoline_source_path().read_bytes()
            finally:
                first_checked.set()

        def second_start() -> bytes:
            self.assertTrue(half_written.wait(timeout=10))
            return daemon.trampoline_source_path().read_bytes()

        with (
            mock.patch.object(daemon, "_bundled_trampoline_path", return_value=bundled),
            # shutil.copy2 goes through this function too.
            mock.patch.object(shutil, "copyfile", side_effect=slow_copyfile),
            ThreadPoolExecutor(2) as pool,
        ):
            first, second = pool.submit(first_start), pool.submit(second_start)
            self.assertEqual(first.result(), content)
            self.assertEqual(second.result(), content)
        # One finished file, and no temporary files left behind.
        self.assertEqual(len(list(daemon.assets_dir().iterdir())), 1)

    def test_macos_signs_the_copy_before_it_gets_its_final_name(self) -> None:
        from running_process import daemon

        bundled = self._package("mac", b"mach-o")
        signed: list[Path] = []

        def codesign(command: list[str], **_: object) -> None:
            signed.append(Path(command[-1]))
            self.assertEqual(signed[-1].read_bytes(), b"mach-o")
            self.assertEqual(list(daemon.assets_dir().iterdir()), signed)

        with (
            mock.patch.object(daemon.sys, "platform", "darwin"),
            mock.patch.object(daemon, "_bundled_trampoline_path", return_value=bundled),
            mock.patch.object(daemon.subprocess, "run", side_effect=codesign),
        ):
            dest = daemon.trampoline_source_path()
            self.assertEqual(daemon.trampoline_source_path(), dest)
            self.assertEqual(list(daemon.assets_dir().iterdir()), [dest])
        self.assertEqual(len(signed), 1)
        self.assertNotEqual(signed[0], dest)

    def test_rename_refused_because_another_start_won(self) -> None:
        """Windows refuses to replace a trampoline that is already running."""
        from running_process import daemon

        bundled = self._package("win", b"trampoline")

        def refuse(source: str | Path, dest: str | Path) -> None:
            shutil.copyfile(source, dest)
            raise PermissionError("in use")

        with (
            mock.patch.object(daemon, "_bundled_trampoline_path", return_value=bundled),
            mock.patch.object(daemon.os, "replace", side_effect=refuse),
        ):
            dest = daemon.trampoline_source_path()
            self.assertEqual(list(daemon.assets_dir().iterdir()), [dest])
