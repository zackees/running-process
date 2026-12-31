from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ci.dev_build import repo_python
from ci.soldr import cargo_command

ROOT = Path(__file__).resolve().parent.parent
# Local default. A cold `cargo fmt --all` or `clippy --workspace` does not
# finish in 10s, so the old value made `./lint` fail on the developer's own
# machine while CI (which sets RUNNING_PROCESS_LINT_COMMAND_TIMEOUT_SECONDS
# to 300 in ci-preflight.yml) passed. Set the env var to empty or 0 to
# disable supervision entirely.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 300.0
COMMAND_TIMEOUT_ENV = "RUNNING_PROCESS_LINT_COMMAND_TIMEOUT_SECONDS"


def run(cmd: list[str]) -> int:
    _, clean_env = load_env_helpers()
    return subprocess.run(cmd, cwd=ROOT, env=clean_env()).returncode


def load_env_helpers():
    from ci.env import activate, clean_env

    return activate, clean_env


def command_timeout_seconds() -> float | None:
    configured = os.environ.get(COMMAND_TIMEOUT_ENV)
    if configured is None:
        return DEFAULT_COMMAND_TIMEOUT_SECONDS
    configured = configured.strip()
    if not configured:
        return None
    timeout = float(configured)
    if timeout <= 0:
        return None
    return timeout


def supervised_command(python: Path, *command: str) -> list[str]:
    timeout = command_timeout_seconds()
    if timeout is None:
        return list(command)
    return [
        str(python),
        "-m",
        "running_process.cli",
        "--timeout",
        str(timeout),
        "--",
        *command,
    ]


def main(argv: list[str] | None = None) -> int:
    # `--no-rust` (used by the consolidated host lint lane): skip rustfmt,
    # Clippy, and Dylint here because `soldr lint` runs Rust linting directly.
    args = sys.argv[1:] if argv is None else argv
    rust = "--no-rust" not in args
    activate, _ = load_env_helpers()
    activate()
    python = repo_python()
    if run(supervised_command(python, str(python), "-m", "ci.protocol_bindings")) != 0:
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.version_check")) != 0:
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.wheel_abi_guard")) != 0:
        return 1
    # #1216: no workflow cache step may save from a pull_request run.
    if run(supervised_command(python, str(python), "-m", "ci.cache_save_guard")) != 0:
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.spawn_path_guard")) != 0:
        return 1
    if run(
        supervised_command(python, str(python), "-m", "ci.nextest_filter_guard")
    ) != 0:
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.platform_boundary")) != 0:
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.async_compliance_guard")) != 0:
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.minimal_async_platform_graph"))
        != 0
    ):
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.kernel_substrate_contract"))
        != 0
    ):
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.backend_identity_contract"))
        != 0
    ):
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.frame_v1_codec_contract"))
        != 0
    ):
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.daemon_registration_contract"))
        != 0
    ):
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.daemon_registration_v2_contract"))
        != 0
    ):
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.parity_manifest")) != 0:
        print(
            "lint: sync/async parity manifest is out of date. See "
            "docs/ASYNC_API_PARITY.md; a new public member needs a row in "
            "docs/async_api_parity.toml.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.api_snapshot")) != 0:
        print(
            "lint: the public sync API changed. Run "
            "`python -m ci.api_snapshot --write` and explain the diff; a "
            "rename, removal, or reordered parameter needs the justification "
            "#849 governs.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.sync_test_audit")) != 0:
        print(
            "lint: a baselined synchronous test disappeared. Deleting the test "
            "that would notice a sync regression is how one ships; if the "
            "removal is intended, run `python -m ci.sync_test_audit --write`.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.docker_manifest_guard"))
        != 0
    ):
        return 1
    if run(supervised_command(python, str(python), "-m", "ci.jemalloc_guard")) != 0:
        return 1
    if (
        run(supervised_command(python, str(python), "-m", "ci.cross_compiler_guard"))
        != 0
    ):
        return 1
    # `--check`, not write mode. Plain `cargo fmt --all` reformats the tree
    # and exits 0 whether or not it changed anything, so it can essentially
    # never fail: CI would reformat its checkout, throw it away, and report
    # green while the committed tree drifted. It also silently rewrote
    # contributors' working trees, sweeping unrelated files into their
    # commits. Verifying instead of mutating fixes both. See #694.
    if rust and (
        run(supervised_command(python, *cargo_command("fmt", "--all", "--", "--check")))
        != 0
    ):
        print(
            "lint: formatting drift detected. Run `soldr cargo fmt --all` and "
            "commit the result.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if rust and (
        run(
            supervised_command(
                python,
                *cargo_command(
                    "clippy",
                    "--workspace",
                    "--all-targets",
                    "--",
                    "-D",
                    "warnings",
                ),
            )
        )
        != 0
    ):
        return 1
    if (
        run(
            supervised_command(
                python,
                str(python),
                "-m",
                "ruff",
                "check",
                "--fix",
                "src",
                "tests",
                "ci",
            )
        )
        != 0
    ):
        return 1
    if (
        run(
            supervised_command(
                python,
                str(python),
                "-m",
                "pyrighter",  # ci-lint: allow GEN-039 pyrighter via repo venv
                "--baselinemode",
                "lock",
            )
        )
        != 0
    ):
        return 1
    # KeyboardInterrupt discipline (KBI001/KBI002). Scoped to `src`: the rule
    # is about library code, where an interrupt on a worker thread has to
    # reach the main thread to be seen at all. Test helpers that swallow
    # exceptions in an availability probe are not that.
    if (
        run(
            supervised_command(
                python,
                str(python),
                "-m",
                "ci.lint_python.keyboard_interrupt_checker",
                "src",
                "--exclude",
                ".venv",
                "venv",
                "dist",
                ".build",
            )
        )
        != 0
    ):
        print(
            "lint: KeyboardInterrupt handling violations. See CLAUDE.md "
            "'Keyboard interrupts'; suppress a deliberate exception with "
            "`# noqa: KBI002` and a comment saying why.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    # Both custom Dylint libraries over the workspace (#1224). Unsupervised:
    # a cold build of the nightly lint dependencies outlasts the per-command
    # timeout, and the module skips (or, with RUNNING_PROCESS_REQUIRE_DYLINT=1,
    # fails) by itself when the pinned toolchain is absent.
    if rust and run([str(python), "-m", "ci.dylint_gate"]) != 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
