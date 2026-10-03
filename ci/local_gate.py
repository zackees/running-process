#!/usr/bin/env python3
"""running-process's local gate (zackees/ci.yml#166/#177/#198, GATE-001..010).

A superset of the remote quick gate (`ci.yml`'s `Linux x64 checks`), split
into lanes so `ci-lint local-gate run` can cache each one on its inputs and
write one `Ci-Attestation:` trailer per gate it proves:

    uv run --no-project --python 3.11 python ci/local_gate.py               # every lane
    uv run --no-project --python 3.11 python ci/local_gate.py --lane static  # = Gate static
    uv run --no-project --python 3.11 python ci/local_gate.py --list

Do not call this directly before pushing; call it through the attesting
wrapper, which runs it on a clean tree and stamps HEAD:

    uvx --from git+https://github.com/zackees/ci.yml@<CI_LINT_REF> ci-lint local-gate run

Lanes:

- `static`: the repository's pure-Python guards, ruff and the
  KeyboardInterrupt checker. No build, seconds. The remote `gate-static` job
  runs exactly `ci/local_gate.py --lane static` (GATE-001 mirror).
- `dylint`: both repo-owned Dylint libraries -- their fixture tests and the
  two workspace passes -- with the pinned nightly, exactly the remote
  `dylint (linux-x86)` job (`ci/dylint_gate.py`, required, never skipped).
- `lint`: `./lint` in bosn's managed Linux stack (`bosn run --task lint`):
  native dev build, then rustfmt --check, Clippy -D warnings and every
  `ci.lint` stage, the remote preflight's Lint step.
- `tests`: `./test` in bosn (`bosn run --task test`): testbins, the Rust
  workspace under nextest and pytest against the dev wheel, the remote
  preflight's Unit Tests step.
- `contracts`: the preflight's minimal-feature contract stages and the
  every-binary daemon build, in bosn (`bosn run --task contracts`).

Native macOS/Windows execution and the integration tests (opt-in labels)
stay remote. Each check's output goes to a file and is shown only when it
fails (no pipe capture, PY-003).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The zackees/ci.yml commit whose ci_lint this repository uses; ci.yml's
# `ci-mode` job checks out the same SHA.
CI_LINT_REF = "c10ef7b229c551bb5dfacf95b634e87c6dbc2a8e"
PY = ("uv", "run", "--no-project", "--python", "3.11")
# ruff pinned to uv.lock's dev-group version, without syncing the project
# (a sync is a full native rebuild).
RUFF_VERSION = "0.15.9"
DYLINT_NIGHTLY = "nightly-2026-04-16"
LINT_DIRS = ("lints/running-process-env-literal", "lints/running-process-platform-boundary")
STATIC_GUARDS = (
    "version_check",
    "wheel_abi_guard",
    "cache_save_guard",
    "spawn_path_guard",
    "nextest_filter_guard",
    "platform_boundary",
    "async_compliance_guard",
    "minimal_async_platform_graph",
    "parity_manifest",
    "api_snapshot",
    "sync_test_audit",
    "docker_manifest_guard",
    "jemalloc_guard",
    "cross_compiler_guard",
)
# bosn's own defaults are too short for a cold native build plus the suite.
BOSN_RUN = ("bosn", "run", "--deadline-ms", "7200000", "--output-limit", "67108864", "--task")
LANES = ("static", "dylint", "lint", "tests", "contracts")


@dataclass(frozen=True)
class Check:
    name: str
    argv: tuple[str, ...]
    lane: str
    cwd: str = "."
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Outcome:
    check: Check
    returncode: int
    seconds: float
    log: str


def checks() -> tuple[Check, ...]:
    out: list[Check] = [
        Check(f"guard {name}", (*PY, "python", "-m", f"ci.{name}"), "static")
        for name in STATIC_GUARDS
    ]
    out.append(
        Check(
            "ruff",
            (*PY, "--with", f"ruff=={RUFF_VERSION}", "ruff", "check", "src", "tests", "ci"),
            "static",
        )
    )
    out.append(
        Check(
            "keyboard-interrupt checker",
            (
                *PY,
                "python",
                "-m",
                "ci.lint_python.keyboard_interrupt_checker",
                "src",
                "--exclude",
                ".venv",
                "venv",
                "dist",
                ".build",
            ),
            "static",
        )
    )
    fixture_target = str(ROOT / "target" / "dylint" / "fixtures")
    for lint_dir in LINT_DIRS:
        out.append(
            Check(
                f"dylint fixture {Path(lint_dir).name}",
                ("soldr", "rustup", "run", DYLINT_NIGHTLY, "cargo", "test", "--locked"),
                "dylint",
                cwd=lint_dir,
                env=(("CARGO_TARGET_DIR", fixture_target),),
            )
        )
    out.append(
        Check(
            "dylint workspace gate",
            (*PY, "python", "-m", "ci.dylint_gate"),
            "dylint",
            env=(("RUNNING_PROCESS_REQUIRE_DYLINT", "1"),),
        )
    )
    out.append(Check("./lint (bosn)", (*BOSN_RUN, "lint"), "lint"))
    out.append(Check("./test (bosn)", (*BOSN_RUN, "test"), "tests"))
    out.append(Check("contract stages + daemon bins (bosn)", (*BOSN_RUN, "contracts"), "contracts"))
    return tuple(out)


def run_check(check: Check) -> Outcome:
    env = {**os.environ, **dict(check.env)}
    if check.argv[:2] == ("bosn", "run"):
        # bosn.toml mounts the tree read-only at /work and a volume at
        # /work/target; Docker cannot create that mountpoint inside a
        # read-only bind, so a fresh worktree needs the (ignored) directory.
        (ROOT / "target").mkdir(exist_ok=True)
    start = time.monotonic()
    with tempfile.NamedTemporaryFile(
        "w+", prefix="local-gate-", suffix=".log", delete=False
    ) as log:
        proc = subprocess.run(
            list(check.argv),
            cwd=ROOT / check.cwd,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        name = log.name
    return Outcome(check, proc.returncode, time.monotonic() - start, name)


def contracts_stage() -> int:
    """Inside the bosn container: the preflight's contract stages, then every
    binary with the daemon feature (the step that caught #760)."""

    sys.path.insert(0, str(ROOT))
    from ci.soldr import cargo_command

    stages = (
        "test-async-semantic-capture",
        "test-backend-identity",
        "test-frame-v1-codec",
        "test-daemon-registration",
        "test-daemon-registration-v2",
    )
    for stage in stages:
        print(f"== python -m ci {stage}", flush=True)
        if (
            subprocess.run([sys.executable, "-m", "ci", stage], cwd=ROOT, check=False).returncode
            != 0
        ):
            return 1
    bins = cargo_command("build", "-p", "running-process", "--features", "daemon", "--bins")
    print(f"== {' '.join(bins)}", flush=True)
    return subprocess.run(bins, cwd=ROOT, check=False).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--lane", choices=LANES, action="append", help="run only this lane (repeatable)"
    )
    parser.add_argument("--list", action="store_true", help="list checks and exit")
    parser.add_argument("--container-stage", choices=("contracts",), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.container_stage == "contracts":
        return contracts_stage()
    selected = [c for c in checks() if not args.lane or c.lane in args.lane]
    if args.list:
        for c in selected:
            print(f"{c.lane:10} {c.name}: {' '.join(c.argv)}")
        return 0
    failed = 0
    for check in selected:
        outcome = run_check(check)
        status = "ok" if outcome.returncode == 0 else f"FAIL ({outcome.returncode})"
        print(f"[{check.lane}] {check.name}: {status} in {outcome.seconds:.1f}s", flush=True)
        if outcome.returncode != 0:
            failed += 1
            sys.stdout.write(
                Path(outcome.log).read_text(encoding="utf-8", errors="replace")[-20000:]
            )
            sys.stdout.flush()
        Path(outcome.log).unlink(missing_ok=True)
    print(f"local gate: {len(selected) - failed}/{len(selected)} checks passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
