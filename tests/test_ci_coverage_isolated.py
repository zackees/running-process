from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ci import coverage_isolated
from ci.coverage_workspace import CoverageStageError, CoverageWorkspace

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="private coverage is Linux-only")


def _fixture(tmp_path: Path) -> tuple[Path, CoverageWorkspace]:
    checkout, snapshot, evidence = (
        tmp_path / "checkout",
        tmp_path / "snapshot",
        tmp_path / "evidence",
    )
    for path in (checkout, snapshot, evidence):
        path.mkdir()
    for root in (checkout, snapshot):
        (root / "src").mkdir()
        (root / "src" / "lib.rs").write_text("pub fn f() {}\n")
        (root / "src" / "running_process").mkdir()
        (root / "src" / "running_process" / "__init__.py").write_text("def f(): return 1\n")
    installed = snapshot / ".venv/lib/python3.13/site-packages/running_process"
    installed.mkdir(parents=True)
    (installed / "__init__.py").write_text("def f(): return 1\n")
    return checkout, CoverageWorkspace(snapshot, evidence, snapshot / ".venv/bin/python", {})


def test_runs_once_then_maps_reports_and_keeps_raw_evidence(monkeypatch, tmp_path: Path) -> None:
    checkout, workspace = _fixture(tmp_path)
    calls = []
    monkeypatch.setattr(coverage_isolated, "prepare_coverage_workspace", lambda *_: workspace)

    def fake_stage(name, command, root, env):
        calls.append((name, command, root, env))
        (workspace.evidence / "coverage-full.log").write_text("full test output")
        (root / "coverage-rust.lcov").write_text(
            f"SF:{root / 'src/lib.rs'}\nDA:1,1\nend_of_record\n"
        )
        (root / "coverage-python.xml").write_text(
            f"<coverage><sources><source>{root}</source></sources><packages><package><classes>"
            '<class filename=".venv/lib/python3.13/site-packages/running_process/__init__.py"/>'
            "</classes></package></packages></coverage>"
        )

    monkeypatch.setattr(coverage_isolated, "_run_stage", fake_stage)
    rust, python = coverage_isolated.run_isolated_coverage(checkout, tmp_path)
    assert len(calls) == 1
    assert calls[0][1][-3:] == ["-m", "ci.test", "--coverage"]
    assert str(checkout / "src/lib.rs") in rust.read_text()
    assert 'filename="src/running_process/__init__.py"' in python.read_text()
    assert (workspace.evidence / "coverage-full.log").read_text() == "full test output"
    assert (workspace.root / "coverage-rust.lcov").is_file()
    assert (workspace.root / "coverage-python.xml").is_file()


def test_failed_stage_does_not_retry_or_publish_reports(monkeypatch, tmp_path: Path) -> None:
    checkout, workspace = _fixture(tmp_path)
    calls = []
    monkeypatch.setattr(coverage_isolated, "prepare_coverage_workspace", lambda *_: workspace)

    def fail(name, command, root, env):
        calls.append(command)
        log = workspace.evidence / "coverage-runner.log"
        log.write_text("failure evidence")
        raise CoverageStageError(name, 23, log)

    monkeypatch.setattr(coverage_isolated, "_run_stage", fail)
    with pytest.raises(CoverageStageError) as error:
        coverage_isolated.run_isolated_coverage(checkout, tmp_path)
    assert error.value.returncode == 23
    assert len(calls) == 1
    assert error.value.log.read_text() == "failure evidence"
    assert not (workspace.evidence / "coverage-rust-mapped.lcov").exists()


def test_cli_retains_child_exit_status(monkeypatch, tmp_path: Path, capsys) -> None:
    log = tmp_path / "failed.log"
    monkeypatch.setattr(
        coverage_isolated,
        "run_isolated_coverage",
        lambda *_: (_ for _ in ()).throw(CoverageStageError("coverage-runner", 23, log)),
    )
    assert (
        coverage_isolated.main(["--source", str(tmp_path), "--evidence-parent", str(tmp_path)])
        == 23
    )
    assert str(log) in capsys.readouterr().err


def test_report_failure_names_retained_evidence(monkeypatch, tmp_path: Path) -> None:
    checkout, workspace = _fixture(tmp_path)
    monkeypatch.setattr(coverage_isolated, "prepare_coverage_workspace", lambda *_: workspace)
    monkeypatch.setattr(coverage_isolated, "_run_stage", lambda *_: None)
    with pytest.raises(coverage_isolated.CoverageMapError, match="raw evidence") as error:
        coverage_isolated.run_isolated_coverage(checkout, tmp_path)
    assert str(workspace.evidence) in str(error.value)


def test_invalid_rust_report_names_retained_evidence(monkeypatch, tmp_path: Path) -> None:
    checkout, workspace = _fixture(tmp_path)
    monkeypatch.setattr(coverage_isolated, "prepare_coverage_workspace", lambda *_: workspace)

    def invalid_report(_name, _command, root, _env):
        (root / "coverage-rust.lcov").write_bytes(b"SF:\xff\n")
        (root / "coverage-python.xml").write_text("<coverage><sources/></coverage>")

    monkeypatch.setattr(coverage_isolated, "_run_stage", invalid_report)
    with pytest.raises(coverage_isolated.CoverageMapError, match="raw evidence") as error:
        coverage_isolated.run_isolated_coverage(checkout, tmp_path)
    assert str(workspace.evidence) in str(error.value)


def test_cli_prints_bounded_failure_evidence(monkeypatch, tmp_path: Path, capsys) -> None:
    log = tmp_path / "failed.log"
    log.write_text("passed\nerror: specific failure\nwarning: important warning\n")
    monkeypatch.setattr(
        coverage_isolated,
        "run_isolated_coverage",
        lambda *_: (_ for _ in ()).throw(CoverageStageError("coverage-runner", 23, log)),
    )
    assert (
        coverage_isolated.main(["--source", str(tmp_path), "--evidence-parent", str(tmp_path)])
        == 23
    )
    error = capsys.readouterr().err
    assert "specific failure" in error
    assert "important warning" in error
    assert "passed" not in error
    assert str(log) in error
