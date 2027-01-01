"""`./push` hands the branch to the prooft runner, which lints and attests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PUSH = ROOT / "push"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell entry point")
@pytest.mark.parametrize("exit_code", [0, 1])
def test_push_runs_pinned_prooft_and_keeps_its_exit_code(tmp_path: Path, exit_code: int) -> None:
    stub = tmp_path / "uvx"
    stub.write_text(f'#!/bin/sh\necho "$@" > "{tmp_path}/argv"\nexit {exit_code}\n')
    stub.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\necho "$@" > "{tmp_path}/uv-argv"\n')
    uv.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    result = subprocess.run([str(PUSH), "--no-pr"], cwd=tmp_path, env=env, check=False)

    assert result.returncode == exit_code
    argv = (tmp_path / "argv").read_text().split()
    assert argv[0] == "--from"
    assert argv[1].startswith("git+https://github.com/forge-ci/prooft@")
    assert len(argv[1].rsplit("@", 1)[1]) == 40
    assert argv[2:] == ["prooft", "--push", "--no-pr"]
    sync = (tmp_path / "uv-argv").read_text().split()
    assert sync[:2] == ["sync", "--frozen"]
    assert "--no-install-project" in sync
