"""Managed Cargo and maturin command helpers.

Rust commands go through Soldr even for instrumented builds. Missing Soldr
fails at execution instead of silently using an ambient compiler.
"""

from __future__ import annotations

import os

# Coverage builds need maturin and llvm-cov to share an instrumented target.
COVERAGE_MODE_ENV = "RUNNING_PROCESS_COVERAGE_MODE"


def cargo_command(*args: str) -> list[str]:
    if os.environ.get(COVERAGE_MODE_ENV) == "1":
        # Preserve llvm-cov's inherited RUSTC_WRAPPER rather than installing
        # Soldr's caching wrapper over the instrumentation.
        return ["soldr", "--no-cache", "cargo", *args]
    return ["soldr", "cargo", *args]


def maturin_command(python: str, *args: str) -> list[str]:
    return [python, "-m", "maturin", *args]
