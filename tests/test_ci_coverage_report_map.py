from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from ci.coverage_report_map import CoverageMapError, map_coverage_reports

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="safe report mapping is Linux-only")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _reports(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    checkout, snapshot, evidence = (
        tmp_path / "checkout",
        tmp_path / "snapshot",
        tmp_path / "evidence",
    )
    checkout.mkdir()
    snapshot.mkdir()
    evidence.mkdir()
    _write(checkout / "crates/core/src/lib.rs", "pub fn f() {}\n")
    _write(snapshot / "crates/core/src/lib.rs", "pub fn f() {}\n")
    _write(checkout / "src/running_process/__init__.py", "def f(): return 1\n")
    installed = snapshot / ".venv/lib/python3.13/site-packages/running_process/__init__.py"
    _write(installed, "def f(): return 1\n")
    rust = evidence / "raw.lcov"
    rust.write_text(f"TN:\nSF:{snapshot / 'crates/core/src/lib.rs'}\nDA:1,1\nend_of_record\n")
    python = evidence / "raw.xml"
    python.write_text(
        f"<coverage><sources><source>{snapshot}</source></sources><packages><package>"
        '<classes><class filename=".venv/lib/python3.13/site-packages/running_process/'
        '__init__.py" line-rate="1"/></classes></package></packages></coverage>'
    )
    return checkout, snapshot, evidence, rust, python


def test_maps_rust_and_installed_python_to_matching_checkout_without_overwriting(
    tmp_path: Path,
) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    raw_rust, raw_python = rust.read_bytes(), python.read_bytes()
    mapped_rust, mapped_python = map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert f"SF:{checkout / 'crates/core/src/lib.rs'}\n" in mapped_rust.read_text()
    root = ET.parse(mapped_python).getroot()
    assert root.findtext("./sources/source") == str(checkout)
    assert root.find(".//class").get("filename") == "src/running_process/__init__.py"
    assert rust.read_bytes() == raw_rust
    assert python.read_bytes() == raw_python


def test_changed_checkout_source_fails_without_creating_reports(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    _write(checkout / "src/running_process/__init__.py", "def f(): return 2\n")
    with pytest.raises(CoverageMapError, match="source changed"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()
    assert not (evidence / "coverage-python-mapped.xml").exists()


def test_missing_checkout_source_fails_without_creating_reports(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    (checkout / "crates/core/src/lib.rs").rename(checkout / "crates/core/src/moved.rs")
    with pytest.raises(CoverageMapError, match="cannot safely verify coverage source"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()


def test_ambiguous_python_source_fails_closed(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    _write(snapshot / "one/dup.py", "one")
    _write(snapshot / "two/dup.py", "two")
    python.write_text(
        f"<coverage><sources><source>{snapshot / 'one'}</source>"
        f"<source>{snapshot / 'two'}</source></sources>"
        '<packages><package><classes><class filename="dup.py"/></classes></package></packages>'
        "</coverage>"
    )
    with pytest.raises(CoverageMapError, match="uniquely resolve"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()


def test_rejects_reports_in_original_or_snapshot_tree(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    with pytest.raises(CoverageMapError, match="outside source trees"):
        map_coverage_reports(snapshot, checkout, rust, python, checkout)
    with pytest.raises(CoverageMapError, match="outside source trees"):
        map_coverage_reports(snapshot, checkout, rust, python, snapshot)


def test_missing_snapshot_rust_source_fails_closed(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    source = snapshot / "crates/core/src/lib.rs"
    source.rename(source.with_name("moved.rs"))
    with pytest.raises(CoverageMapError, match="snapshot coverage source is missing"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()


def test_checkout_symlink_is_not_treated_as_the_original_source(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    source = checkout / "crates/core/src/lib.rs"
    external = tmp_path / "external.rs"
    external.write_text(source.read_text())
    source.rename(source.with_name("moved.rs"))
    try:
        source.symlink_to(external)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(CoverageMapError, match="cannot safely verify coverage source"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()
    assert external.read_text() == "pub fn f() {}\n"


def test_rust_report_cannot_bypass_snapshot_via_checkout_path(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    original = checkout / "crates/core/src/lib.rs"
    original.write_text("changed after snapshot")
    rust.write_text(f"SF:{original}\nDA:1,1\nend_of_record\n")
    with pytest.raises(CoverageMapError, match="bypasses snapshot"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-rust-mapped.lcov").exists()


def test_python_report_cannot_bypass_snapshot_via_checkout_path(tmp_path: Path) -> None:
    checkout, snapshot, evidence, rust, python = _reports(tmp_path)
    package = checkout / "src/running_process"
    (package / "__init__.py").write_text("changed after snapshot")
    python.write_text(
        f"<coverage><sources><source>{package}</source></sources>"
        '<packages><package><classes><class filename="__init__.py"/></classes>'
        "</package></packages></coverage>"
    )
    with pytest.raises(CoverageMapError, match="bypasses snapshot"):
        map_coverage_reports(snapshot, checkout, rust, python, evidence)
    assert not (evidence / "coverage-python-mapped.xml").exists()
