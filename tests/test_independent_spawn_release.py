"""Release constraints introduced by the independent broker protocol edge."""

import unittest
from pathlib import Path

from ci import release_publish, version_check

ROOT = Path(__file__).resolve().parents[1]


class IndependentSpawnReleaseTests(unittest.TestCase):
    def test_workflow_publishes_protocol_before_platform(self):
        workflow = (ROOT / ".github/workflows/auto-release.yml").read_text(encoding="utf-8")
        self.assertIn('order="$(python3 ci/release_publish.py crates)"', workflow)
        # #974 PR 4: the probe depends on the platform facade, so platform
        # must be on the registry before the probe resolves.
        expected = (
            "running-process-protocol",
            "running-process-platform-internal",
            "running-process-probe",
            "running-process",
            "running-process-probe-daemon",
            "running-process-py",
        )
        self.assertEqual(release_publish.PUBLISH_ORDER, expected)

    def test_version_gate_tracks_platform_protocol_pin(self):
        manifest = "crates/running-process-platform-internal/Cargo.toml"
        matches = [pattern for path, pattern in version_check.SOURCES if path == manifest]
        self.assertTrue(matches, "platform's optional protocol dependency must stay lockstep")
        for pattern in matches:
            value = version_check._extract_version(ROOT / manifest, pattern)
            workspace = version_check._extract_version(
                ROOT / "Cargo.toml", r'^version\s*=\s*"([^"]+)"'
            )
            self.assertEqual(value, workspace)


if __name__ == "__main__":
    unittest.main()
