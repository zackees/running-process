"""macOS and Windows jobs run nightly and for release, never on an ordinary push."""

from __future__ import annotations

import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
NATIVE = {"ci-output-shutdown.yml": "native-shutdown", "independent-spawn.yml": "native-spawn"}


def job(workflow: str, name: str) -> str:
    """The text of one top-level job."""
    lines = (WORKFLOWS / workflow).read_text(encoding="utf-8").split(f"\n  {name}:\n", 1)[1]
    body = []
    for line in lines.splitlines():
        if line.startswith("  ") and not line.startswith("   ") and line.endswith(":"):
            break
        body.append(line)
    return "\n".join(body)


class NativeReleaseTests(unittest.TestCase):
    def test_pushes_select_linux_only(self):
        gate = "(inputs.native || github.event_name == 'workflow_dispatch')"
        self.assertIn("if: ${{ inputs.native }}", job("ci-output-shutdown.yml", "shutdown-native"))
        linux = job("ci-output-shutdown.yml", "shutdown")
        self.assertNotIn("macos", linux)
        self.assertNotIn("windows", linux)
        self.assertIn(gate, job("independent-spawn.yml", "scheduler"))

    def test_nightly_calls_the_native_jobs(self):
        for workflow, name in NATIVE.items():
            body = job("ci.yml", name)
            self.assertIn(f"uses: ./.github/workflows/{workflow}", body)
            self.assertIn(".full }}", body)
            self.assertIn("native: true", body)

    def test_release_tests_the_exact_commit_before_publishing(self):
        for workflow, name in NATIVE.items():
            body = job("auto-release.yml", name)
            self.assertIn(f"uses: ./.github/workflows/{workflow}", body)
            self.assertIn("native: true", body)
            self.assertIn("ref: ${{ needs.preflight.outputs.checkout_ref }}", body)
            checkouts = (WORKFLOWS / workflow).read_text(encoding="utf-8")
            self.assertEqual(
                checkouts.count("uses: actions/checkout@v4"),
                checkouts.count("ref: ${{ inputs.ref || github.sha }}"),
            )
            # Both ways to PyPI start here; PyPI itself needs one of them.
            for first in ("publish-release", "resume-release"):
                body = job("auto-release.yml", first)
                self.assertIn(f"      - {name}\n", body)
                self.assertNotIn("always()", body)


if __name__ == "__main__":
    unittest.main()
