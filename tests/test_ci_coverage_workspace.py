from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

from ci import coverage_workspace

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="private snapshots are Linux-only")
_REAL_ANCESTOR_CHECK = coverage_workspace._trusted_cargo_ancestor


@pytest.fixture(autouse=True)
def _trusted_test_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests use fake tools; permit the pytest temp root while retaining checks
    # for every other ancestor. Production must reject writable /tmp.
    temp_root = Path(tempfile.gettempdir()).resolve()
    monkeypatch.setattr(
        coverage_workspace,
        "_trusted_cargo_ancestor",
        lambda directory: directory == temp_root or _REAL_ANCESTOR_CHECK(directory),
    )


def test_real_ancestor_check_rejects_shared_tmp() -> None:
    temp_root = Path(tempfile.gettempdir()).resolve()
    if temp_root.stat().st_mode & 0o022:
        assert not _REAL_ANCESTOR_CHECK(temp_root)


def test_preparation_keeps_original_and_uses_owned_paths(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    (source / "Cargo.toml").write_text("dirty source")
    (source / "target").mkdir()
    (source / "target" / "keep").write_text("existing target")
    (source / ".venv").mkdir()
    (source / ".venv" / "keep").write_text("existing environment")
    monkeypatch.setenv("PYTHONPATH", "/user/python")
    monkeypatch.setenv("CARGO_TARGET_DIR", "/user/target")
    monkeypatch.setenv("RUSTC_WRAPPER", "/user/wrapper")
    monkeypatch.setenv("CARGO", "/user/native-cargo")
    monkeypatch.setenv("CARGO_HOME", "/user/cargo-home")
    monkeypatch.setenv("SOLDR_CACHE_DIR", "/user/soldr-cache")
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: sys.executable)
    calls = []

    def fake_stage(name, command, root, env):
        calls.append((name, command, root, env.copy()))
        if name == "dependencies":
            python = root / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("owned interpreter")

    monkeypatch.setattr(coverage_workspace, "_run_stage", fake_stage)
    prepared = coverage_workspace.prepare_coverage_workspace(source, evidence)

    assert prepared.root != source
    assert (prepared.root / "Cargo.toml").read_text() == "dirty source"
    assert (source / "target" / "keep").read_text() == "existing target"
    assert (source / ".venv" / "keep").read_text() == "existing environment"
    assert prepared.env["CARGO_TARGET_DIR"] == str(prepared.root / "target")
    assert prepared.env["ZCCACHE_DISABLE"] == "1"
    assert prepared.env["UV_NO_BUILD"] == "1"
    assert prepared.env["CARGO_HOME"] == str(prepared.evidence / "cargo-home")
    assert prepared.env["SOLDR_CACHE_DIR"] == str(prepared.evidence / "soldr-cache")
    assert prepared.env["HOME"] == str(prepared.evidence / "home")
    assert prepared.env["TMPDIR"] == str(prepared.evidence / "tmp")
    assert "PYTHONPATH" not in prepared.env
    assert "CARGO" not in prepared.env
    assert "RUSTC_WRAPPER" not in prepared.env
    assert prepared.env["PATH"].split(os.pathsep)[0] == str(prepared.evidence / "soldr-shims")
    assert [call[0] for call in calls] == ["soldr-shims", "dependencies"]
    assert calls[1][1][1:4] == ["sync", "--locked", "--no-install-project"]
    assert prepared.python.read_text() == "owned interpreter"


def test_failed_stage_retains_log_and_does_not_mutate_input(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    (source / "input").write_text("original")
    executable = tmp_path / "fake-soldr"
    executable.write_text(
        f"#!{sys.executable}\nimport sys\nprint('stage failure evidence')\nsys.exit(7)\n"
    )
    executable.chmod(0o700)
    monkeypatch.setattr(
        coverage_workspace.shutil,
        "which",
        lambda name: str(executable) if name == "soldr" else sys.executable,
    )
    with pytest.raises(RuntimeError, match=r"soldr-shims failed \(7\).*evidence"):
        coverage_workspace.prepare_coverage_workspace(source, evidence)
    assert (source / "input").read_text() == "original"
    logs = list(evidence.glob("coverage-*/soldr-shims.log"))
    assert len(logs) == 1
    assert logs[0].read_text().strip() == "stage failure evidence"


def test_conflicting_compiler_settings_fail_closed(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: sys.executable)
    monkeypatch.setenv("RUSTFLAGS", "--cfg custom")
    with pytest.raises(RuntimeError, match="cannot yet preserve RUSTFLAGS"):
        coverage_workspace.prepare_coverage_workspace(source, evidence)
    assert list(evidence.glob("coverage-*/source"))


def test_source_cargo_config_fails_closed(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    (source / ".cargo").mkdir(parents=True)
    (source / ".cargo" / "config.toml").write_text('[build]\ntarget-dir="/outside"\n')
    evidence.mkdir(mode=0o700)
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: sys.executable)
    monkeypatch.delenv("RUSTFLAGS", raising=False)
    with pytest.raises(RuntimeError, match="cannot yet validate Cargo config"):
        coverage_workspace.prepare_coverage_workspace(source, evidence)
    assert (source / ".cargo" / "config.toml").is_file()


def test_real_staging_children_receive_owned_homes(monkeypatch, tmp_path: Path) -> None:
    source, evidence, tools_dir = tmp_path / "source", tmp_path / "evidence", tmp_path / "tools"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    tools_dir.mkdir()
    (source / "input").write_text("source")
    user_home = tmp_path / "user-home"
    user_home.mkdir()
    sentinel = user_home / "keep"
    sentinel.write_text("unchanged")
    keys = ("HOME", "CARGO_HOME", "RUSTUP_HOME", "SOLDR_CACHE_DIR", "UV_CACHE_DIR", "TMPDIR")
    for key in keys:
        monkeypatch.setenv(key, str(user_home))
    for key in ("RUSTFLAGS", "RUSTDOCFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUSTC_WORKSPACE_WRAPPER"):
        monkeypatch.delenv(key, raising=False)
    script = f"""#!{sys.executable}
import os
from pathlib import Path
keys = {keys!r}
root = Path(os.environ["HOME"]).parent
if not all(Path(os.environ[key]).is_relative_to(root) for key in keys):
    raise SystemExit(37)
if Path(__file__).name == "uv":
    python = Path(os.environ["UV_PROJECT_ENVIRONMENT"]) / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("isolated")
"""
    for name in ("soldr", "uv"):
        executable = tools_dir / name
        executable.write_text(script)
        executable.chmod(0o700)
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: str(tools_dir / name))

    prepared = coverage_workspace.prepare_coverage_workspace(source, evidence)

    assert prepared.python.read_text() == "isolated"
    assert sentinel.read_text() == "unchanged"
    assert (prepared.evidence / "soldr-shims.log").is_file()
    assert (prepared.evidence / "dependencies.log").is_file()


def test_ancestor_and_nested_cargo_configs_are_rejected(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: sys.executable)
    for key in ("RUSTFLAGS", "RUSTDOCFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUSTC_WORKSPACE_WRAPPER"):
        monkeypatch.delenv(key, raising=False)
    (source / "nested" / ".cargo").mkdir(parents=True)
    (source / "nested" / ".cargo" / "config").write_text("[build]\n")
    with pytest.raises(RuntimeError, match="cannot yet validate Cargo config"):
        coverage_workspace.prepare_coverage_workspace(source, evidence)
    nested = source / "nested" / ".cargo" / "config"
    nested.rename(source / "nested" / ".cargo" / "saved-config")
    (evidence / ".cargo").mkdir()
    (evidence / ".cargo" / "config.toml").write_text('[build]\ntarget-dir="/outside"\n')
    with pytest.raises(RuntimeError, match="cannot yet validate Cargo config"):
        coverage_workspace.prepare_coverage_workspace(source, evidence)
    assert nested.with_name("saved-config").is_file()


def test_writable_ancestor_is_rejected(monkeypatch, tmp_path: Path) -> None:
    source, parent = tmp_path / "source", tmp_path / "writable"
    source.mkdir()
    parent.mkdir(mode=0o700)
    parent.chmod(0o777)
    evidence = parent / "evidence"
    evidence.mkdir(mode=0o700)
    monkeypatch.setattr(coverage_workspace.shutil, "which", lambda name: sys.executable)
    for key in ("RUSTFLAGS", "RUSTDOCFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUSTC_WORKSPACE_WRAPPER"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(
        RuntimeError, match="writable evidence ancestor|untrusted Cargo config ancestor"
    ):
        coverage_workspace.prepare_coverage_workspace(source, evidence)


def test_known_lint_configs_are_preserved_but_modified_config_is_rejected(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    for relative in coverage_workspace._KNOWN_LINT_CONFIGS:
        config = root / relative
        config.parent.mkdir(parents=True)
        config.write_text('[target."cfg(all())"]\nlinker = "dylint-link"\n')
    coverage_workspace._reject_unverified_cargo_config(root)
    changed = root / "lints/running-process-env-literal/.cargo/config.toml"
    changed.write_text('[build]\ntarget-dir = "/user/target"\n')
    with pytest.raises(RuntimeError, match="cannot yet validate Cargo config"):
        coverage_workspace._reject_unverified_cargo_config(root)


def test_interruption_stops_owned_group_and_reports_uncertainty(tmp_path: Path) -> None:
    import select
    import signal
    import subprocess
    import time

    root = tmp_path / "source"
    root.mkdir()
    marker = tmp_path / "child-pids"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(60)\n"
    )
    wrapper = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from ci.coverage_workspace import CoverageStageError, _run_stage\n"
        "try:\n"
        f"    _run_stage('interrupted', [sys.executable, {str(child_script)!r}], "
        f"Path({str(root)!r}), os.environ.copy())\n"
        "except CoverageStageError as e:\n"
        "    print(f'{e.returncode} {e.cleanup_unverified}', flush=True)\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    log = tmp_path / "supervisor.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [sys.executable, "-c", wrapper],
            stdout=stream,
            stderr=subprocess.STDOUT,
            cwd=Path(__file__).resolve().parents[1],
            start_new_session=True,
        )
        pidfds = []
        try:
            deadline = time.monotonic() + 10
            while not marker.is_file() and time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            assert marker.is_file(), "test child did not start"
            pidfds = [os.pidfd_open(int(pid)) for pid in marker.read_text().split()]
            assert len(pidfds) == 2
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=15) == 0
            poller = select.poll()
            for fd in pidfds:
                poller.register(fd, select.POLLIN)
            remaining = set(pidfds)
            deadline = time.monotonic() + 10
            while remaining and time.monotonic() < deadline:
                for fd, _ in poller.poll(200):
                    remaining.discard(fd)
                    poller.unregister(fd)
            assert not remaining, "owned child processes survived interruption"
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            for fd in pidfds:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.close(fd)
    assert "-15 True" in log.read_text()
    assert (tmp_path / "interrupted.log").is_file()


def test_signal_at_child_exit_cannot_report_success(monkeypatch, tmp_path: Path) -> None:
    import signal

    root = tmp_path / "source"
    root.mkdir()
    real_waitid = os.waitid
    sent = False

    def signal_after_exit(*args):
        nonlocal sent
        result = real_waitid(*args)
        if result and not sent:
            sent = True
            signal.raise_signal(signal.SIGTERM)
        return result

    monkeypatch.setattr(coverage_workspace.os, "waitid", signal_after_exit)
    with pytest.raises(coverage_workspace.CoverageStageError) as error:
        coverage_workspace._run_stage(
            "exit-race", [sys.executable, "-c", "pass"], root, os.environ.copy()
        )
    assert sent
    assert error.value.returncode == -signal.SIGTERM
    assert error.value.cleanup_unverified


def test_wait_error_stops_the_owned_child(monkeypatch, tmp_path: Path) -> None:
    import subprocess

    root = tmp_path / "source"
    root.mkdir()
    real_popen = subprocess.Popen
    children = []

    def capture_popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    def fail_waitid(*_args):
        raise OSError("injected wait failure")

    monkeypatch.setattr(coverage_workspace.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(coverage_workspace.os, "waitid", fail_waitid)
    with pytest.raises(coverage_workspace.CoverageStageError) as error:
        coverage_workspace._run_stage(
            "wait-error",
            [sys.executable, "-c", "import time; time.sleep(60)"],
            root,
            os.environ.copy(),
        )
    assert len(children) == 1
    assert children[0].poll() is not None
    assert error.value.cleanup_unverified
    assert error.value.returncode == 1
