"""Run coverage in a retained private workspace and map verified reports.

This entrypoint is deliberately separate until real nested Soldr/maturin
routing and the CI artifact handoff are validated.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ci.coverage_failure_report import failure_excerpt
from ci.coverage_report_map import CoverageMapError, map_coverage_reports
from ci.coverage_workspace import CoverageStageError, _run_stage, prepare_coverage_workspace


def run_isolated_coverage(source: Path, evidence_parent: Path) -> tuple[Path, Path]:
    """Run the standard full coverage suite once, retaining all raw evidence."""
    checkout = source.resolve(strict=True)
    workspace = prepare_coverage_workspace(checkout, evidence_parent)
    command = [str(workspace.python), "-m", "ci.test", "--coverage"]
    _run_stage("coverage-runner", command, workspace.root, workspace.env)
    try:
        return map_coverage_reports(
            workspace.root,
            checkout,
            workspace.root / "coverage-rust.lcov",
            workspace.root / "coverage-python.xml",
            workspace.evidence,
        )
    except (CoverageMapError, OSError, UnicodeError) as exc:
        raise CoverageMapError(f"{exc}; raw evidence: {workspace.evidence}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--evidence-parent", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        rust, python = run_isolated_coverage(args.source, args.evidence_parent)
    except CoverageStageError as exc:
        print(str(exc), file=sys.stderr)
        try:
            print(failure_excerpt(exc.log), file=sys.stderr)
        except OSError:
            print("Could not read the retained stage log.", file=sys.stderr)
        return 128 - exc.returncode if exc.returncode < 0 else exc.returncode
    except (CoverageMapError, OSError, RuntimeError) as exc:
        print(f"isolated coverage failed: {exc}", file=sys.stderr)
        return 1
    print(f"Rust coverage: {rust}\nPython coverage: {python}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
