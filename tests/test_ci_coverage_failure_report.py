from __future__ import annotations

from pathlib import Path

from ci.coverage_failure_report import failure_excerpt


def test_reports_failure_after_long_stream_without_passing_chatter(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    with log.open("wb") as stream:
        stream.write(b"PASS routine test\n" * 150_000)
        stream.write(b"\x1b[31merror: important compile failure\x1b[0m\n")
        stream.write(b"warning: relevant deprecation\n")
    report = failure_excerpt(log)
    assert "important compile failure" in report
    assert "relevant deprecation" in report
    assert "PASS routine" not in report
    assert "\x1b" not in report
    assert len(report.encode()) <= 3200


def test_marker_spanning_a_chunk_inside_a_long_line_is_found(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_bytes(b" " * 4093 + b"error: split marker\n")
    assert "split marker" in failure_excerpt(log)


def test_many_failures_are_bounded_and_point_to_the_log(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text("".join(f"error: failure {index}\n" for index in range(5000)))
    report = failure_excerpt(log)
    assert "failure 0" in report
    assert "failure 4999" in report
    assert "Additional diagnostics" in report
    assert len(report.encode()) <= 3200


def test_no_signal_is_explicit(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text("no useful diagnostic\n")
    assert "inspect the retained log" in failure_excerpt(log)


def test_long_unicode_early_errors_do_not_hide_last_failure(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text(
        "".join(f"error: {'界' * 1800} early-{i}\n" for i in range(4)) + "error: last failure\n"
    )
    report = failure_excerpt(log)
    assert "last failure" in report
    assert len(report.encode()) <= 3200


def test_passing_names_are_suppressed_but_explicit_warnings_are_kept(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text(
        "PASS test error handling\n"
        "test warning expected ... ok\n"
        "tests/test_foo.py PASSED warning expected\n"
        "PASS test warning: real warning detail\n"
        "error: real failure\n"
    )
    report = failure_excerpt(log)
    assert "PASS test error handling" not in report
    assert "warning expected" not in report
    assert "real warning detail" in report
    assert "real failure" in report


def test_oversized_passing_lines_keep_their_classification(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text(
        "PASS "
        + "x" * 5000
        + " error handling\n"
        + "test "
        + "x" * 5000
        + " warning expected ... ok\n"
        + "PASS "
        + "x" * 5000
        + " warning: actual warning\n"
        + "error: actual failure\n"
    )
    report = failure_excerpt(log)
    assert "error handling" not in report
    assert "warning expected" not in report
    assert "actual warning" in report
    assert "actual failure" in report


def test_explicit_warning_amid_many_passing_name_matches_is_retained(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text(
        "PASS "
        + "error handling " * 800
        + "warning: genuine warning "
        + "error handling " * 800
        + "\n"
    )
    report = failure_excerpt(log)
    assert "genuine warning" in report


def test_explicit_warning_amid_generic_nonpassing_line_is_retained(tmp_path: Path) -> None:
    log = tmp_path / "coverage.log"
    log.write_text(
        "error handling " * 800 + "warning: genuine warning " + "error handling " * 800 + "\n"
    )
    report = failure_excerpt(log)
    assert "genuine warning" in report
    assert len(report.encode()) <= 3200
