"""Exercise the same event boundary used on the CI mode runner."""

from __future__ import annotations

import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class CiPlanTests(unittest.TestCase):
    def decision(self, event: str, trusted: str = "true", skip: str = "true", full: str = ""):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "outputs"
            with patch.dict(
                os.environ,
                GITHUB_OUTPUT=str(output),
                GITHUB_EVENT_NAME=event,
                GITHUB_REF="refs/heads/main",
                TRUSTED=trusted,
                SKIP_LINT=skip,
                FULL=full,
            ):
                runpy.run_path(str(ROOT / ".github/scripts/ci_plan.py"), run_name="__main__")
            result = json.loads(output.read_text().removeprefix("plan="))
            self.assertTrue(all(type(value) is bool for value in result.values()))
            return {key for key, enabled in result.items() if enabled}

    def test_verified_pull_request_skips_only_lint(self):
        # A lint proof never stands in for tests: there is no merge queue.
        self.assertEqual(self.decision("pull_request", full="true"), {"quick"})

    def test_unproven_pull_request_runs_hosted_lint_instead_of_failing(self):
        # GATE-003: attestation is optional, including for forks.
        for trust, skip in (("", ""), ("true", "false"), ("true", ""), ("false", "true")):
            self.assertEqual(self.decision("pull_request", trust, skip), {"quick", "run_lint"})

    def test_repository_contracts_run_even_when_lint_is_proven(self):
        # `soldr lint` does not cover these guards, so a lint proof cannot either.
        workflow = (ROOT / ".github/workflows/ci-preflight.yml").read_text(encoding="utf-8")
        self.assertIn("ci.lint --guards-only", workflow)

    def test_queue_always_tests_and_only_reuses_verified_lint(self):
        self.assertEqual(self.decision("merge_group"), {"queue", "quick"})
        self.assertEqual(self.decision("merge_group", skip=""), {"queue", "quick", "run_lint"})

    def test_main_and_nightly_ignore_pr_proof(self):
        self.assertEqual(self.decision("push"), {"quick", "run_lint", "save_remote"})
        self.assertEqual(self.decision("schedule"), {"full", "run_lint", "maintenance"})
        self.assertEqual(self.decision("workflow_dispatch", full="true"), {"full", "run_lint"})
        self.assertEqual(self.decision("workflow_dispatch"), {"quick", "run_lint"})

    def test_attestation_covers_both_libraries_and_all_targets(self):
        import tomllib

        metadata = tomllib.loads((ROOT / "Cargo.toml").read_text())["workspace"]["metadata"][
            "soldr"
        ]
        proof = (ROOT / "ci-attestations.yml").read_text()
        self.assertNotIn("ci/", proof)
        for target in metadata["targets"]:
            for check in ("clippy", "dylint"):
                self.assertIn(f"    - rust/{target}/{check}\n", proof)
        for check in ("ruff-check", "ruff-format", "pyrighter"):
            self.assertIn(f"    - python/all/{check}\n", proof)
        libraries = (ROOT / "dylint.toml").read_text()
        for crate in (ROOT / "lints").glob("*/Cargo.toml"):
            self.assertIn(crate.parent.name, libraries)
