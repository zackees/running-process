"""Prepare retained, owned inputs for a future isolated coverage runner.

Coverage execution and report publication are intentionally not wired here;
callers must still validate nested tool routing and report source mapping.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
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


def _run_stage(name: str, command: list[str], root: Path, env: dict[str, str]) -> None:
    log = root.parent / f"{name}.log"
    try:
        with log.open("xb") as stream:
            result = subprocess.run(
                command,
                cwd=root,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=False,
            )
    except OSError as exc:
        raise RuntimeError(f"coverage {name} could not start; evidence: {log}: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"coverage {name} failed ({result.returncode}); evidence: {log}")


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
