"""Nice value, priority enum, and posix_pty_command wrapping."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

# `_pty_command` moved to the `_command` sub-module in the #151 refactor;
# patch its sub-module so the production lookup sees changes.
import running_process.pty._command as pty_module
from running_process import (
    CpuPriority,
    InteractiveMode,
    RunningProcess,
)
from tests.process_helpers import (
    WINDOWS_BELOW_NORMAL_PRIORITY_CLASS,
    windows_priority_class_script,
)
from tests.pty._pty_helpers import _read_until_contains

# Lowering niceness needs CAP_SYS_NICE. The local gate runs its whole process
# tree SCHED_IDLE at nice 10, so a fixed request for nice 5 (including
# ``CpuPriority.LOW``) is a privileged *decrease* there and is refused. Hosted
# CI runs at nice 0, where nice 5 is an ordinary increase.
_LOW_NICE = 5


def _current_nice() -> int:
    return os.nice(0)


def _positive_nice_request() -> int:
    """A positive niceness never below this process's own (POSIX only)."""
    return max(_LOW_NICE, _current_nice())


def _low_priority_is_privileged() -> bool:
    """True when ``CpuPriority.LOW`` would lower this process's niceness."""
    return _current_nice() > _LOW_NICE


def test_pseudo_terminal_can_set_positive_nice() -> None:
    if sys.platform == "win32":
        process = RunningProcess.pseudo_terminal(
            [
                sys.executable,
                "-c",
                f"{windows_priority_class_script()}\nimport time\ntime.sleep(0.3)",
            ],
            text=True,
            nice=5,
        )
        output = _read_until_contains(process, str(WINDOWS_BELOW_NORMAL_PRIORITY_CLASS))
        assert str(WINDOWS_BELOW_NORMAL_PRIORITY_CLASS) in output
        assert process.wait(timeout=5) == 0
        return

    requested = _positive_nice_request()
    process = RunningProcess.pseudo_terminal(
        [sys.executable, "-c", "import os, time; time.sleep(0.3); print(os.nice(0), flush=True)"],
        text=True,
        nice=requested,
    )
    output = _read_until_contains(process, str(requested))
    assert int(output.strip().splitlines()[-1]) == requested
    assert process.wait(timeout=5) == 0


def test_posix_pty_command_wraps_nice_before_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pty_module.sys, "platform", "darwin")

    command = pty_module._pty_command(["python", "-c", "print('x')"], False, 5)

    assert command[0] == sys.executable
    assert command[1:4] == [
        "-c",
        "import os, sys\n"
        "os.setpriority(os.PRIO_PROCESS, 0, int(sys.argv[1]))\n"
        "os.execvp(sys.argv[2], sys.argv[2:])\n",
        "5",
    ]
    assert command[4:] == ["python", "-c", "print('x')"]


def test_pseudo_terminal_accepts_priority_enum() -> None:
    process = RunningProcess.pseudo_terminal(
        [sys.executable, "-c", "import os, time; time.sleep(0.3); print(os.nice(0), flush=True)"]
        if sys.platform != "win32"
        else [
            sys.executable,
            "-c",
            f"{windows_priority_class_script()}\nimport time\ntime.sleep(0.3)",
        ],
        text=True,
        nice=CpuPriority.LOW,
    )
    if sys.platform == "win32":
        output = _read_until_contains(process, str(WINDOWS_BELOW_NORMAL_PRIORITY_CLASS))
        assert str(WINDOWS_BELOW_NORMAL_PRIORITY_CLASS) in output
        assert process.wait(timeout=5) == 0
    elif _low_priority_is_privileged():
        # The PTY child applies the niceness itself before exec, so the
        # refusal surfaces as the child's PermissionError and a failed exit.
        output = _read_until_contains(process, "PermissionError")
        assert "PermissionError: [Errno 13]" in output
        assert process.wait(timeout=5) != 0
    else:
        output = _read_until_contains(process, str(_LOW_NICE))
        assert int(output.strip().splitlines()[-1]) == _LOW_NICE
        assert process.wait(timeout=5) == 0


def test_interactive_can_set_positive_nice() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        output_path = Path(temp_dir) / "nice.txt"
        if sys.platform == "win32":
            script = windows_priority_class_script(output_path=output_path)
            expected = WINDOWS_BELOW_NORMAL_PRIORITY_CLASS
        else:
            script = (
                "from pathlib import Path\n"
                "import os\n"
                "import time\n"
                "time.sleep(0.3)\n"
                f"Path(r'{output_path}').write_text(str(os.nice(0)), encoding='utf-8')\n"
            )
            expected = _positive_nice_request()

        process = RunningProcess.interactive(
            [sys.executable, "-c", script],
            mode=InteractiveMode.CONSOLE_SHARED,
            nice=5 if sys.platform == "win32" else expected,
        )
        assert process.wait(timeout=5) == 0
        observed = int(output_path.read_text(encoding="utf-8"))
        if sys.platform == "win32":
            assert observed >= expected
        else:
            assert observed == expected


def test_interactive_accepts_priority_enum() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        output_path = Path(temp_dir) / "nice.txt"
        if sys.platform == "win32":
            script = windows_priority_class_script(output_path=output_path)
            expected = WINDOWS_BELOW_NORMAL_PRIORITY_CLASS
        else:
            script = (
                "from pathlib import Path\n"
                "import os\n"
                "import time\n"
                "time.sleep(0.3)\n"
                "Path(r'"
                f"{output_path}"
                "').write_text(str(os.nice(0)), encoding='utf-8')\n"
            )
            expected = _LOW_NICE
            if _low_priority_is_privileged():
                # Spawn applies the niceness before exec and fails fast.
                with pytest.raises(
                    RuntimeError,
                    match=r"^failed to spawn process: Permission denied \(os error 13\)$",
                ):
                    RunningProcess.interactive(
                        [sys.executable, "-c", script],
                        mode=InteractiveMode.CONSOLE_SHARED,
                        nice=CpuPriority.LOW,
                    )
                assert not output_path.exists()
                return

        process = RunningProcess.interactive(
            [sys.executable, "-c", script],
            mode=InteractiveMode.CONSOLE_SHARED,
            nice=CpuPriority.LOW,
        )
        assert process.wait(timeout=5) == 0
        observed = int(output_path.read_text(encoding="utf-8"))
        if sys.platform == "win32":
            assert observed >= expected
        else:
            assert observed == expected
