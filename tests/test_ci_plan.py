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
    def decision(
        self,
        event: str,
        trusted: str = "true",
        skip: str = "true",
        full: str = "",
        hosted: str = "",
    ):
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
                HOSTED_VALIDATION=hosted,
            ):
                runpy.run_path(str(ROOT / ".github/scripts/ci_plan.py"), run_name="__main__")
            result = json.loads(output.read_text().removeprefix("plan="))
            self.assertTrue(all(type(value) is bool for value in result.values()))
            return {key for key, enabled in result.items() if enabled}

    def test_verified_pull_request_has_no_hosted_work(self):
        self.assertEqual(self.decision("pull_request", full="true"), set())

    def test_incomplete_proof_cannot_admit_a_pr(self):
        for trust, skip in (("", "true"), ("true", "false"), ("true", ""), ("false", "true")):
            with self.assertRaises(ValueError):
                self.decision("pull_request", trust, skip)

    def test_hosted_policy_validation_is_pr_only(self):
        self.assertEqual(self.decision("pull_request", "false", "false", hosted="true"), set())
        self.assertEqual(
            self.decision("merge_group", "false", "false", hosted="true"),
            {"queue", "quick", "run_lint"},
        )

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
