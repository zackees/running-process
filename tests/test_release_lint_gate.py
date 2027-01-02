"""PR and queue heads may skip lint on a proof, so a release lints for real."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "auto-release.yml"
).read_text(encoding="utf-8")


def _job(name: str) -> str:
    match = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", WORKFLOW)
    assert match, name
    return match[1]


def test_release_lint_runs_soldr_lint_on_the_release_commit_and_reads_no_proof() -> None:
    job = _job("lint-release-gate")
    assert "ref: ${{ needs.preflight.outputs.checkout_ref }}" in job
    assert "run: soldr lint --check --cross-dylint --lib --bins" in job
    assert "continue-on-error" not in job
    assert "local-gate" not in job
    assert "skip_lint" not in job


@pytest.mark.parametrize("publisher", ["publish-release", "resume-release"])
def test_nothing_publishes_without_the_release_lint(publisher: str) -> None:
    job = _job(publisher)
    assert "- lint-release-gate\n" in job
    # A job with a status function must check the results itself; others inherit
    # success(). PyPI, crates.io and "latest" come after one of these two.
    if re.search(r"(always|cancelled)\(\)", job):
        assert "release_publish.py require-needs" in job
