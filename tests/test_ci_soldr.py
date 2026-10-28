from __future__ import annotations

from ci import soldr


def test_cargo_command_keeps_soldr_when_unavailable(monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.delenv(soldr.COVERAGE_MODE_ENV, raising=False)
    assert soldr.cargo_command("test", "--workspace") == ["soldr", "cargo", "test", "--workspace"]


def test_cargo_command_routes_all_subcommands_in_coverage(monkeypatch) -> None:
    monkeypatch.setenv(soldr.COVERAGE_MODE_ENV, "1")
    monkeypatch.setenv("RUNNING_PROCESS_DIRECT_CARGO", "1")
    for subcommand in ("clippy", "fmt", "llvm-cov", "build", "check", "package"):
        assert soldr.cargo_command(subcommand, "--workspace") == [
            "soldr",
            "--no-cache",
            "cargo",
            subcommand,
            "--workspace",
        ]


def test_maturin_command_uses_python_module() -> None:
    assert soldr.maturin_command("/tmp/python", "build", "--release") == [
        "/tmp/python",
        "-m",
        "maturin",
        "build",
        "--release",
    ]
