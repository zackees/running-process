from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from ci import test as ci_test

_REAL_PROBE_TREE_FIXTURE = ci_test._probe_tree_fixture


@pytest.fixture(autouse=True)
def _isolate_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every test in this module hermetic w.r.t. CI diagnostics envs.

    `RUNNING_PROCESS_TEST_NOCAPTURE=1` is a local debugging opt-in that
    makes nextest forward println!s through. When this env var leaks into
    the test process, `ci/test.py` appends `--no-capture` and the static
    command-shape assertions in this module no longer match.
    """
    monkeypatch.delenv("RUNNING_PROCESS_TEST_NOCAPTURE", raising=False)
    monkeypatch.setattr(ci_test, "_ensure_nextest_installed", lambda: True)
    monkeypatch.setattr(ci_test, "_probe_tree_fixture", lambda: "running-process-probe v1 :: ")


def _expected_build_testbins_cmd() -> list[str]:
    """Fixtures are built once up front so tests only look them up (#747)."""
    return ["cargo", "build", "-p", "testbins"]


def _expected_build_tokio_fixture_cmd() -> list[str]:
    """The console-subscriber fixture is a separate workspace (#788).

    Built with `--cfg tokio_unstable` via `extra_env`, which cargo cannot
    scope to one crate inside a workspace.
    """
    return ["cargo", "build", "--manifest-path", "testbins-tokio/Cargo.toml"]


def _expected_cargo_build_tests_cmd() -> list[str]:
    """Build the expected unsupervised nextest --no-run command."""
    return ["cargo", "nextest", "run", "--workspace", "--no-run"]


def _expected_cargo_test_cmd() -> list[str]:
    """Build the nextest command; nextest owns per-test timeouts."""
    cmd = [
        "cargo",
        "nextest",
        "run",
        "--workspace",
    ]
    if ci_test.sys.platform == "win32":
        cmd += ["--test-threads", "1"]
    return cmd


def _expected_daemon_spawn_cmd() -> list[str]:
    """Build the scoped daemon SESSION and environment-policy E2E pass."""
    cmd = [
        "cargo",
        "nextest",
        "run",
        "-p",
        "running-process",
        "--features",
        "daemon",
        "--lib",
        "--test",
        "daemon_integration",
        "-E",
        "test(compile_session) | test(/^daemon_environment_policy_test::/)",
    ]
    if ci_test.sys.platform == "win32":
        cmd += ["--test-threads", "1"]
    return cmd


def _expected_seam_test_cmd() -> list[str]:
    """Build the expected nextest-native test-seams pass (#433 R4)."""
    cmd = [
        "cargo",
        "nextest",
        "run",
        "-p",
        "running-process",
        "--features",
        "test-seams",
        "--test",
        "broker",
        "-E",
        "test(fake_backend)",
    ]
    if ci_test.sys.platform == "win32":
        cmd += ["--test-threads", "1"]
    return cmd


def test_coverage_xml_command_is_unconditional_on_live_tests() -> None:
    python = Path("/tmp/fake-venv/bin/python")

    assert ci_test._coverage_xml_command(python) == [
        str(python),
        "-m",
        "coverage",
        "xml",
        "-o",
        "coverage-python.xml",
    ]


def test_rust_coverage_runs_all_features_and_excludes_test_fixtures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])

    assert ci_test._rust_coverage_test_command() == [
        "cargo",
        "nextest",
        "run",
        "--workspace",
        "--all-features",
        "-E",
        "not test(/^brokered_backend_ui::/)",
    ]
    assert ci_test._brokered_backend_ui_test_command() == [
        "cargo",
        "nextest",
        "run",
        "-p",
        "running-process",
        "--features",
        "client",
        "--test",
        "broker",
        "-E",
        "test(/^brokered_backend_ui::/)",
        "--no-capture",
    ]
    assert ci_test._rust_coverage_example_commands() == [
        [
            "cargo",
            "run",
            "-p",
            "running-process",
            "--all-features",
            "--example",
            "handoff_rollout_evidence",
            "--",
            "driver",
        ],
        [
            "cargo",
            "run",
            "-p",
            "running-process",
            "--all-features",
            "--example",
            "session_relay_evidence",
            "--",
            "--smoke",
        ],
    ]
    assert ci_test._rust_coverage_binary_build_command() == [
        "cargo",
        "build",
        "-p",
        "running-process",
        "-p",
        "running-process-probe-daemon",
        "--all-features",
        "--bins",
    ]
    assert ci_test._rust_coverage_process_smoke_command(
        Path("/tmp/fake-venv/bin/python"),
        {"CARGO_LLVM_COV_TARGET_DIR": "/tmp/coverage-target"},
    ) == [
        str(Path("/tmp/fake-venv/bin/python")),
        "-m",
        "ci.coverage_process_smoke",
        "--bin-dir",
        str(Path("/tmp/coverage-target/debug")),
    ]
    assert ci_test._rust_coverage_report_command() == [
        "cargo",
        "llvm-cov",
        "report",
        "--ignore-filename-regex",
        r"[/\\]testbins[/\\]",
        "--lcov",
        "--output-path",
        "coverage-rust.lcov",
    ]


def test_rust_coverage_environment_parses_external_test_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = "\n".join(
        [
            "LLVM_PROFILE_FILE=/tmp/target/process-%p.profraw",
            "RUSTC_WRAPPER=/tmp/bin/coverage-wrapper",
            "CARGO_LLVM_COV=1",
            "CARGO_LLVM_COV_TARGET_DIR=/tmp/target",
            "diagnostic text without an assignment",
        ]
    )
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["tool", *args])
    monkeypatch.setattr(
        ci_test.subprocess,
        "run",
        lambda *args, **kwargs: ci_test.subprocess.CompletedProcess(args[0], 0, output, ""),
    )

    coverage_env = ci_test._rust_coverage_environment()

    assert coverage_env["LLVM_PROFILE_FILE"].endswith("process-%p.profraw")
    assert coverage_env["RUSTC_WRAPPER"] == "/tmp/bin/coverage-wrapper"
    assert ci_test._rust_coverage_profile_dir(coverage_env) == Path("/tmp/target")


def test_decode_coverage_environment_value_removes_posix_shell_quotes() -> None:
    unit_separator = "\x1f"
    encoded = f"'-C{unit_separator}instrument-coverage{unit_separator}--cfg=coverage'"

    assert ci_test._decode_coverage_environment_value(encoded, posix=True) == (
        f"-C{unit_separator}instrument-coverage{unit_separator}--cfg=coverage"
    )
    assert ci_test._decode_coverage_environment_value(encoded, posix=False) == encoded


@pytest.mark.parametrize("copy_denied", [False, True])
def test_prune_invalid_profraw_preserves_evidence_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    copy_denied: bool,
) -> None:
    profile_dir = tmp_path / "profiles"
    bad_dir = tmp_path / "logs" / "bad-profraw"
    profile_dir.mkdir()
    valid = profile_dir / "valid.profraw"
    invalid = profile_dir / "nested" / "invalid.profraw"
    invalid.parent.mkdir()
    valid.write_bytes(b"valid-profile")
    invalid.write_bytes(b"rejected-profile")

    fake_profdata = tmp_path / "fake_llvm_profdata.py"
    fake_profdata.write_text(
        "\n".join(
            [
                "import pathlib",
                "import sys",
                "if sys.argv[1] == '--version':",
                "    print('LLVM fake-profdata 21.1.8')",
                "    raise SystemExit(0)",
                "profile = pathlib.Path(sys.argv[-1])",
                "raise SystemExit(23 if profile.name.startswith('invalid') else 0)",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RUNNER_OS", "fake-linux")
    monkeypatch.setenv("GITHUB_RUN_ID", "123456")
    monkeypatch.setenv("GITHUB_SHA", "deadbeef")
    if copy_denied:
        monkeypatch.setattr(
            ci_test.shutil,
            "copy2",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                PermissionError("profile is unreadable")
            ),
        )

    count = ci_test._prune_invalid_profraw(
        profile_dir,
        bad_dir=bad_dir,
        profdata_command=[sys.executable, str(fake_profdata)],
    )

    assert count == 1
    assert valid.read_bytes() == b"valid-profile"
    assert not invalid.exists()
    preserved = bad_dir / "nested" / "invalid.profraw"
    if copy_denied:
        assert not preserved.exists()
    else:
        assert preserved.read_bytes() == b"rejected-profile"
    manifest = json.loads((bad_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["llvm_version"] == "LLVM fake-profdata 21.1.8"
    assert manifest["runner_os"] == "fake-linux"
    assert manifest["github_run_id"] == "123456"
    assert manifest["github_commit"] == "deadbeef"
    assert manifest["rejected_profiles"] == [
        {
            "filename": "invalid.profraw",
            "original_path": str(invalid),
            "preserved_path": (
                None
                if copy_denied
                else (
                    "nested\\invalid.profraw"
                    if sys.platform == "win32"
                    else "nested/invalid.profraw"
                )
            ),
            "preservation_error": (
                "PermissionError: profile is unreadable" if copy_denied else None
            ),
            "probe_command": [
                sys.executable,
                str(fake_profdata),
                "show",
                str(invalid),
            ],
            "probe_returncode": 23,
            "probe_signal": None,
            "probe_stderr": "",
            "size_bytes": len(b"rejected-profile"),
        }
    ]


def test_main_runs_pytest_through_running_process_cli(monkeypatch) -> None:
    commands: list[list[str]] = []
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.delenv(ci_test.SKIP_LINUX_DOCKER_ENV, raising=False)
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(
        ci_test,
        "run",
        lambda cmd, extra_env=None: commands.append(list(cmd)) or 0,
    )
    monkeypatch.setattr(
        ci_test,
        "run_live",
        lambda cmd, extra_env=None: commands.append(list(cmd)) or 0,
    )

    result = ci_test.main([])

    python = str(fake_python)
    pytest_timeout = str(ci_test.DEFAULT_PYTEST_TIMEOUT_SECONDS)
    linux_timeout = str(ci_test.DEFAULT_LINUX_TEST_TIMEOUT_SECONDS)
    assert result == 0
    assert commands == [
        _expected_build_testbins_cmd(),
        _expected_build_tokio_fixture_cmd(),
        _expected_cargo_build_tests_cmd(),
        _expected_cargo_test_cmd(),
        _expected_seam_test_cmd(),
        _expected_daemon_spawn_cmd(),
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "not live",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            linux_timeout,
            "--",
            python,
            "-m",
            "ci.linux_docker",
            "all",
            "--output-dir",
            str(ci_test.ROOT / "linux"),
        ],
    ]


def test_main_skips_dev_wheel_reinstall_when_running_under_cli(monkeypatch) -> None:
    called = False

    def fake_ensure_dev_wheel(*args, **kwargs):
        del args, kwargs
        nonlocal called
        called = True
        return "built"

    monkeypatch.setenv(ci_test.IN_RUNNING_PROCESS_ENV, ci_test.IN_RUNNING_PROCESS_VALUE)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", fake_ensure_dev_wheel)
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: 0)

    result = ci_test.main([])

    assert result == 0
    assert called is False


def test_main_skips_linux_docker_preflight_on_github_actions(monkeypatch) -> None:
    commands: list[list[str]] = []
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.setenv(ci_test.GITHUB_ACTIONS_ENV, "true")
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: commands.append(list(cmd)) or 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: commands.append(list(cmd)) or 0)

    result = ci_test.main([])

    python = str(fake_python)
    pytest_timeout = str(ci_test.DEFAULT_PYTEST_TIMEOUT_SECONDS)
    assert result == 0
    assert commands == [
        _expected_build_testbins_cmd(),
        _expected_build_tokio_fixture_cmd(),
        _expected_cargo_build_tests_cmd(),
        _expected_cargo_test_cmd(),
        _expected_seam_test_cmd(),
        _expected_daemon_spawn_cmd(),
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "not live",
        ],
    ]


def test_main_skips_linux_docker_preflight_when_env_requests_it(monkeypatch) -> None:
    commands: list[list[str]] = []
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.setenv(ci_test.SKIP_LINUX_DOCKER_ENV, "1")
    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: commands.append(list(cmd)) or 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: commands.append(list(cmd)) or 0)

    result = ci_test.main([])

    python = str(fake_python)
    pytest_timeout = str(ci_test.DEFAULT_PYTEST_TIMEOUT_SECONDS)
    assert result == 0
    assert commands == [
        _expected_build_testbins_cmd(),
        _expected_build_tokio_fixture_cmd(),
        _expected_cargo_build_tests_cmd(),
        _expected_cargo_test_cmd(),
        _expected_seam_test_cmd(),
        _expected_daemon_spawn_cmd(),
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "not live",
        ],
    ]


def test_parse_args_converts_target_and_selector_to_pytest_k_expr(monkeypatch) -> None:
    monkeypatch.delenv("RUNNING_PROCESS_REQUIRE_NATIVE_DEBUGGER_SYMBOLS", raising=False)

    pytest_args, require_symbols, coverage, live_only, _, _ = ci_test.parse_args(
        ["tests/test_pty_support.py", "timeout_does_not_arm_next_expect"]
    )

    assert pytest_args == [
        "tests/test_pty_support.py",
        "-k",
        "timeout_does_not_arm_next_expect",
    ]
    assert require_symbols is False
    assert coverage is False
    assert live_only is False


def test_parse_args_preserves_explicit_pytest_flags() -> None:
    pytest_args, require_symbols, coverage, live_only, _, _ = ci_test.parse_args(
        ["tests/test_pty_support.py", "-k", "timeout_does_not_arm_next_expect", "-ra"]
    )

    assert pytest_args == [
        "tests/test_pty_support.py",
        "-k",
        "timeout_does_not_arm_next_expect",
        "-ra",
    ]
    assert require_symbols is False
    assert coverage is False
    assert live_only is False


def test_parse_args_tracks_no_skip_without_mutating_env(monkeypatch) -> None:
    monkeypatch.delenv("RUNNING_PROCESS_REQUIRE_NATIVE_DEBUGGER_SYMBOLS", raising=False)

    pytest_args, require_symbols, coverage, live_only, _, _ = ci_test.parse_args(
        ["--no-skip", "tests/test_version.py"]
    )

    assert pytest_args == ["tests/test_version.py"]
    assert require_symbols is True
    assert coverage is False
    assert live_only is False
    assert "RUNNING_PROCESS_REQUIRE_NATIVE_DEBUGGER_SYMBOLS" not in os.environ


def test_parse_args_tracks_live_only_flag() -> None:
    pytest_args, require_symbols, coverage, live_only, _, _ = ci_test.parse_args(
        ["--live-only", "tests/test_pty_support.py"]
    )

    assert pytest_args == ["tests/test_pty_support.py"]
    assert require_symbols is False
    assert coverage is False
    assert live_only is True


def test_pytest_exit_is_acceptable_only_allows_no_tests_for_targeted_runs() -> None:
    assert ci_test._pytest_exit_is_acceptable(0, []) is True
    assert ci_test._pytest_exit_is_acceptable(5, []) is False
    assert ci_test._pytest_exit_is_acceptable(5, ["tests/test_pty_support.py"]) is True


def test_main_allows_targeted_live_selection_with_no_matching_tests(
    monkeypatch,
) -> None:
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.setenv(ci_test.SKIP_LINUX_DOCKER_ENV, "1")
    monkeypatch.setenv("RUNNING_PROCESS_LIVE_TESTS", "1")
    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: 5)

    result = ci_test.main(["tests/test_pty_support.py"])

    assert result == 0


def test_main_live_only_runs_only_live_pytest_through_cli(monkeypatch) -> None:
    commands: list[list[str]] = []
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv(ci_test.SKIP_LINUX_DOCKER_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: commands.append(list(cmd)) or 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: commands.append(list(cmd)) or 0)

    result = ci_test.main(["--live-only", "tests/test_pty_support.py"])

    python = str(fake_python)
    pytest_timeout = str(ci_test.DEFAULT_PYTEST_TIMEOUT_SECONDS)
    assert result == 0
    assert os.environ["RUNNING_PROCESS_LIVE_TESTS"] == "1"
    assert commands == [
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "live",
            "tests/test_pty_support.py",
        ],
    ]


def test_main_builds_release_wheel_before_live_tests_when_symbols_required(
    monkeypatch,
) -> None:
    commands: list[list[str]] = []
    fake_python = Path("/tmp/fake-venv/bin/python")

    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv(ci_test.SKIP_LINUX_DOCKER_ENV, raising=False)
    monkeypatch.setenv("RUNNING_PROCESS_LIVE_TESTS", "1")
    monkeypatch.setenv("RUNNING_PROCESS_REQUIRE_NATIVE_DEBUGGER_SYMBOLS", "0")
    monkeypatch.setattr(ci_test.sys, "executable", str(fake_python))
    monkeypatch.setattr(ci_test.sys, "platform", "win32")
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "run", lambda cmd, extra_env=None: commands.append(list(cmd)) or 0)
    monkeypatch.setattr(ci_test, "run_live", lambda cmd: commands.append(list(cmd)) or 0)

    result = ci_test.main(["--no-skip"])

    python = str(fake_python)
    pytest_timeout = str(ci_test.DEFAULT_PYTEST_TIMEOUT_SECONDS)
    linux_timeout = str(ci_test.DEFAULT_LINUX_TEST_TIMEOUT_SECONDS)
    release_timeout = str(ci_test.DEFAULT_RELEASE_BUILD_TIMEOUT_SECONDS)
    assert result == 0
    assert os.environ["RUNNING_PROCESS_REQUIRE_NATIVE_DEBUGGER_SYMBOLS"] == "1"
    assert commands == [
        _expected_build_testbins_cmd(),
        _expected_build_tokio_fixture_cmd(),
        _expected_cargo_build_tests_cmd(),
        _expected_cargo_test_cmd(),
        _expected_seam_test_cmd(),
        _expected_daemon_spawn_cmd(),
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "not live",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            linux_timeout,
            "--",
            python,
            "-m",
            "ci.linux_docker",
            "all",
            "--output-dir",
            str(ci_test.ROOT / "linux"),
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            release_timeout,
            "--",
            python,
            "build.py",
            "--release",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            pytest_timeout,
            "--",
            python,
            "-m",
            "pytest",
            "-vv",
            "-m",
            "live",
        ],
    ]


def _fake_profdata(tmp_path: Path, body: str) -> list[str]:
    """A stand-in llvm-profdata whose behavior the test dictates."""
    script = tmp_path / "fake_profdata.py"
    script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


def test_describe_abnormal_exit_names_a_signal_death() -> None:
    # POSIX reports a signal death as the negated signal number.
    described = ci_test.describe_abnormal_exit(-4)
    assert described is not None
    assert "signal 4" in described
    assert "SIGILL" in described


def test_describe_abnormal_exit_names_a_windows_fault() -> None:
    # 0xC000001D is STATUS_ILLEGAL_INSTRUCTION, the #626 failure on Windows.
    described = ci_test.describe_abnormal_exit(0xC000001D)
    assert described is not None
    assert "STATUS_ILLEGAL_INSTRUCTION" in described


def test_describe_abnormal_exit_ignores_ordinary_exits() -> None:
    # A tool that ran and objected is not a broken tool; conflating the two is
    # the misreading #626 is about.
    assert ci_test.describe_abnormal_exit(0) is None
    assert ci_test.describe_abnormal_exit(1) is None
    assert ci_test.describe_abnormal_exit(23) is None


def test_llvm_profdata_preflight_accepts_a_working_binary(tmp_path: Path) -> None:
    command = _fake_profdata(
        tmp_path,
        "\n".join(
            [
                "import sys",
                "if sys.argv[1] == '--version':",
                "    print('LLVM fake-profdata 21.1.8')",
                "    raise SystemExit(0)",
                # A merge with no inputs objects; that is a normal exit and
                # must not be mistaken for a broken toolchain.
                "raise SystemExit(1)",
            ]
        ),
    )
    assert ci_test.llvm_profdata_preflight(profdata_command=command) is None


def test_llvm_profdata_preflight_reports_a_faulting_binary(tmp_path: Path) -> None:
    command = _fake_profdata(
        tmp_path,
        "\n".join(
            [
                "import os",
                "import signal",
                "import sys",
                "if sys.argv[1] == '--version':",
                "    print('LLVM fake-profdata 21.1.8')",
                "    raise SystemExit(0)",
                # Die the way #626 dies: a fault during merge, not an exit.
                "if sys.platform == 'win32':",
                "    os._exit(-1073741795)",  # 0xC000001D as a signed int
                "os.kill(os.getpid(), signal.SIGILL)",
            ]
        ),
    )
    diagnostic = ci_test.llvm_profdata_preflight(profdata_command=command)

    assert diagnostic is not None, "a faulting llvm-profdata must be reported"
    assert "#626" in diagnostic
    # The version must be captured from the probe that worked, so an
    # investigator learns which toolchain produced the fault.
    assert "fake-profdata 21.1.8" in diagnostic
    assert "toolchain/CPU incompatibility" in diagnostic


def test_llvm_profdata_preflight_reports_an_unrunnable_binary(tmp_path: Path) -> None:
    missing = str(tmp_path / "does-not-exist")
    diagnostic = ci_test.llvm_profdata_preflight(profdata_command=[missing])
    assert diagnostic is not None
    assert "cannot execute" in diagnostic


def test_llvm_profdata_preflight_is_silent_when_the_binary_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No llvm-profdata at all is not this check's business: coverage should
    # fail on its own terms rather than on a guess from the preflight.
    monkeypatch.setattr(ci_test, "_find_llvm_profdata", lambda: None)
    assert ci_test.llvm_profdata_preflight() is None


def test_main_aborts_coverage_before_running_tests_when_profdata_faults(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preflight must gate the suite, not merely exist.

    Its whole value is being consulted *before* the expensive run, so this
    asserts no command was issued at all.
    """
    commands: list[list[str]] = []

    monkeypatch.setattr(ci_test, "_find_llvm_profdata", lambda: Path("/tmp/llvm-profdata"))
    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "_ensure_nextest_installed", lambda: True)
    monkeypatch.setattr(
        ci_test,
        "run",
        lambda cmd, extra_env=None: commands.append(list(cmd)) or 0,
    )
    monkeypatch.setattr(
        ci_test,
        "llvm_profdata_preflight",
        lambda *args, **kwargs: "coverage: llvm-profdata is unusable (#626).",
    )

    result = ci_test.main(["--coverage"])

    assert result == 1
    assert commands == [], "the suite must not run once the toolchain is known bad"
    assert "#626" in capsys.readouterr().err


def test_main_runs_coverage_when_the_preflight_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard against the preflight blocking a healthy toolchain."""
    monkeypatch.setattr(ci_test, "_find_llvm_profdata", lambda: Path("/tmp/llvm-profdata"))
    monkeypatch.setenv("SOLDR_RUSTC_WRAPPER", "previous-wrapper")
    monkeypatch.setenv("RUSTC_WRAPPER", "previous-rustc-wrapper")
    monkeypatch.setenv("CARGO_TARGET_DIR", "/previous/target")
    monkeypatch.setenv("RUNNING_PROCESS_LLVM_PROFDATA", "/previous/profdata")
    commands: list[list[str]] = []

    monkeypatch.delenv(ci_test.GITHUB_ACTIONS_ENV, raising=False)
    monkeypatch.delenv(ci_test.IN_RUNNING_PROCESS_ENV, raising=False)
    monkeypatch.delenv("RUNNING_PROCESS_LIVE_TESTS", raising=False)
    monkeypatch.delenv(ci_test.SKIP_LINUX_DOCKER_ENV, raising=False)
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["cargo", *args])
    monkeypatch.setattr(ci_test, "ensure_dev_wheel", lambda *args, **kwargs: "built")
    monkeypatch.setattr(ci_test, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(ci_test, "_ensure_nextest_installed", lambda: True)
    monkeypatch.setattr(ci_test, "_prune_invalid_profraw", lambda *a, **k: 0)
    monkeypatch.setattr(ci_test, "llvm_profdata_preflight", lambda *a, **k: None)
    monkeypatch.setattr(
        ci_test,
        "_rust_coverage_environment",
        lambda: {
            "LLVM_PROFILE_FILE": "/tmp/target/process-%p.profraw",
            "RUSTC_WRAPPER": "/tmp/bin/coverage-wrapper",
            "CARGO_LLVM_COV": "1",
            "CARGO_LLVM_COV_TARGET_DIR": "/tmp/target",
        },
    )
    wrappers: list[str | None] = []
    targets: list[str | None] = []
    def capture(cmd, extra_env=None):
        commands.append(list(cmd))
        wrappers.append(os.environ.get("SOLDR_RUSTC_WRAPPER"))
        targets.append(os.environ.get("CARGO_TARGET_DIR"))
        return 0
    monkeypatch.setattr(ci_test, "run", capture)

    result = ci_test.main(["--coverage"])

    assert result == 0
    assert "/tmp/bin/coverage-wrapper" in wrappers
    assert os.environ["SOLDR_RUSTC_WRAPPER"] == "previous-wrapper"
    assert os.environ["RUSTC_WRAPPER"] == "previous-rustc-wrapper"
    assert str(Path("/tmp/target")) in targets
    assert os.environ["CARGO_TARGET_DIR"] == "/previous/target"
    assert os.environ["RUNNING_PROCESS_LLVM_PROFDATA"] == "/previous/profdata"
    assert any("llvm-cov" in " ".join(cmd) for cmd in commands), (
        f"coverage should have run; issued {commands}"
    )
    assert ci_test._brokered_backend_ui_test_command() in commands
    assert ci_test._rust_coverage_test_command() in commands
    for example_command in ci_test._rust_coverage_example_commands():
        assert example_command in commands
    assert not any("ci.linux_docker" in " ".join(cmd) for cmd in commands)


def test_all_features_pass_is_opt_in_and_names_what_it_skips() -> None:
    """#1083's lane must not turn itself on for ordinary runs.

    Every other lane calls `ci.test` with no flags. If either switch
    defaulted to on, the every-feature pass would silently become the
    normal cost of running the suite anywhere.
    """
    _, _, _, _, all_features, rust_only = ci_test.parse_args([])
    assert all_features is False
    assert rust_only is False

    _, _, _, _, all_features, rust_only = ci_test.parse_args(
        ["--all-features", "--rust-only"]
    )
    assert all_features is True
    assert rust_only is True


def test_all_features_build_args_do_not_include_execution_only_flags() -> None:
    assert ci_test._rust_all_features_test_args(build_only=True) == [
        "--all-features",
        "-E",
        "not test(/^brokered_backend_ui::/)",
    ]


def test_all_features_args_exclude_only_the_host_sensitive_ui_binary() -> None:
    """The one exclusion is deliberate and stays visible.

    `brokered_backend_ui` compares recorded rustc diagnostics, which differ
    per host; the rest of the workspace is exactly what this pass exists to
    compile. A second exclusion appearing here silently would narrow the
    lane's coverage without anyone deciding to.
    """
    assert ci_test._rust_all_features_test_args() == [
        "--all-features",
        "--no-fail-fast",
        "-E",
        "not test(/^brokered_backend_ui::/)",
    ]


def test_flags_do_not_leak_into_pytest_arguments() -> None:
    """Both switches are consumed by `ci.test`, not forwarded.

    `parse_args` passes anything it does not recognise through to pytest,
    so a mis-parsed switch would reach pytest as an unknown argument and
    fail the run for a reason unrelated to the tests.
    """
    pytest_args, _, _, _, _, _ = ci_test.parse_args(
        ["--all-features", "--rust-only", "-k", "broker"]
    )
    assert "--all-features" not in pytest_args
    assert "--rust-only" not in pytest_args
    assert pytest_args[-2:] == ["-k", "broker"]


def test_main_restores_coverage_policy_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLDR_RUSTC_WRAPPER", "before")
    monkeypatch.delenv(ci_test.COVERAGE_ENV, raising=False)

    def fail(_argv, _previous):
        os.environ["SOLDR_RUSTC_WRAPPER"] = "during"
        os.environ[ci_test.COVERAGE_ENV] = "1"
        raise RuntimeError("failed")

    monkeypatch.setattr(ci_test, "_main", fail)
    with pytest.raises(RuntimeError, match="failed"):
        ci_test.main(["--coverage"])
    assert os.environ["SOLDR_RUSTC_WRAPPER"] == "before"
    assert ci_test.COVERAGE_ENV not in os.environ


def test_llvm_sysroot_probe_uses_soldr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = []
    monkeypatch.setattr(ci_test, "soldr_command", lambda *args: ["soldr", *args])
    def run(command, **_kwargs):
        calls.append(command)
        return ci_test.subprocess.CompletedProcess(command, 0, str(tmp_path), "")
    monkeypatch.setattr(ci_test.subprocess, "run", run)
    assert ci_test._find_llvm_profdata() is None
    assert calls == [["soldr", "rustc", "--print", "sysroot"]]


def test_probe_tree_fixture_keeps_relevant_dependency_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = "root package\n├── running-process-probe v1 :: \n└── other\n"
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["soldr", "cargo", *args])
    monkeypatch.setattr(
        ci_test.subprocess,
        "run",
        lambda command, **_kwargs: ci_test.subprocess.CompletedProcess(command, 0, output, ""),
    )
    result = _REAL_PROBE_TREE_FIXTURE()
    assert "running-process-probe v1" in result
    assert "other" not in result


@pytest.mark.parametrize(
    ("platform_name", "package", "has_seams"),
    [
        ("linux", "running-process-probe-interposer-linux", True),
        ("darwin", "running-process-probe-interposer-macos", True),
        ("win32", "running-process-probe-interposer-windows", False),
    ],
)
def test_interposer_fixture_build_matches_native_platform(
    monkeypatch: pytest.MonkeyPatch, platform_name: str, package: str, has_seams: bool,
) -> None:
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["soldr", "cargo", *args])
    command = ci_test._interposer_build_command(platform_name)
    assert command[:4] == ["soldr", "cargo", "build", "-p"]
    assert command[4] == package
    assert ("test-seams" in command) is has_seams


def test_probe_tree_fixture_rejects_failed_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_test, "cargo_command", lambda *args: ["soldr", "cargo", *args])
    monkeypatch.setattr(
        ci_test.subprocess, "run",
        lambda command, **_kwargs: ci_test.subprocess.CompletedProcess(command, 1, "", "bad tree"),
    )
    with pytest.raises(RuntimeError, match="bad tree"):
        _REAL_PROBE_TREE_FIXTURE()


@pytest.mark.skipif(os.name != "posix", reason="POSIX profile permissions")
def test_readable_profiles_restore_only_private_owner_read(tmp_path: Path) -> None:
    profile = tmp_path / "process-123.profraw"
    profile.write_bytes(b"profile data")
    profile.chmod(0o200)
    other = tmp_path / "other"
    other.touch(mode=0o200)
    (tmp_path / "link.profraw").symlink_to(other)
    shared = tmp_path / "shared.profraw"
    shared.hardlink_to(other)
    folder = tmp_path / "nested.profraw"
    folder.mkdir(mode=0o700)

    ci_test._restore_profile_read_access(tmp_path)

    assert profile.stat().st_mode & 0o777 == 0o600
    assert profile.read_bytes() == b"profile data"
    assert other.stat().st_mode & 0o777 == 0o200
    assert folder.stat().st_mode & 0o777 == 0o700
