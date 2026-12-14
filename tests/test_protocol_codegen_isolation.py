"""Source-level dependency contract for #1144.

The contract is intentionally structural: a feature branch inside the root
build script would still make Cargo compile its build dependencies.  The
protocol code generator must therefore live outside the published packages.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
ROOT_MANIFEST = ROOT / "crates" / "running-process" / "Cargo.toml"
ROOT_LIB = ROOT / "crates" / "running-process" / "src" / "lib.rs"
ROOT_BROKER_V1 = (
    ROOT / "crates" / "running-process" / "src" / "broker" / "protocol" / "mod.rs"
)
ROOT_BROKER_V2 = (
    ROOT / "crates" / "running-process" / "src" / "broker" / "protocol_v2" / "mod.rs"
)
ROOT_BUILD = ROOT / "crates" / "running-process" / "build.rs"
PROTOCOL = ROOT / "crates" / "running-process-protocol"
PROTOCOL_MANIFEST = PROTOCOL / "Cargo.toml"
PROTOCOL_BUILD = PROTOCOL / "build.rs"


class TestProtocolCodegenIsolation(unittest.TestCase):
    def test_process_only_root_has_no_protocol_build_script(self) -> None:
        """RED before #1144: root build.rs compiles every broker schema."""
        self.assertFalse(ROOT_BUILD.exists())

    def test_client_owns_the_optional_protocol_package(self) -> None:
        manifest = tomllib.loads(ROOT_MANIFEST.read_text(encoding="utf-8"))
        features = manifest["features"]

        # Resolved through the feature graph, not by direct membership: #1193
        # moved the package behind `client`'s `daemon-registration*` and
        # `frame-v1-codec` sub-features, which left this assertion red on
        # main. A process-only build still must not reach the protocol crate.
        seen: set[str] = set()
        pending = ["client"]
        while pending:
            for entry in features.get(pending.pop(), []):
                if entry not in seen:
                    seen.add(entry)
                    if entry in features:
                        pending.append(entry)
        self.assertIn("dep:running-process-protocol", seen)
        protocol = manifest["dependencies"]["running-process-protocol"]
        self.assertTrue(protocol["optional"])
        self.assertEqual(protocol["path"], "../running-process-protocol")
        self.assertNotIn("prost-build", manifest.get("build-dependencies", {}))
        self.assertNotIn("protox", manifest.get("build-dependencies", {}))

    def test_protocol_package_owns_codegen_and_root_reexports_it(self) -> None:
        """The package owns generated types. Only the offline tool compiles schemas."""
        protocol_manifest = tomllib.loads(PROTOCOL_MANIFEST.read_text(encoding="utf-8"))

        self.assertFalse(PROTOCOL_BUILD.exists())
        self.assertNotIn("build-dependencies", protocol_manifest)
        self.assertFalse(protocol_manifest["dependencies"]["prost"]["default-features"])
        generator = tomllib.loads(
            (ROOT / "ci/protocol-gen/Cargo.toml").read_text(encoding="utf-8")
        )
        self.assertFalse(generator["package"]["publish"])
        self.assertIn("prost-build", generator["build-dependencies"])
        self.assertIn("protox", generator["build-dependencies"])
        self.assertIn(
            "running_process_protocol::daemon", ROOT_LIB.read_text(encoding="utf-8")
        )
        self.assertIn(
            "running_process_protocol::broker::v1::*",
            ROOT_BROKER_V1.read_text(encoding="utf-8"),
        )
        self.assertIn(
            "running_process_protocol::broker::v2::*",
            ROOT_BROKER_V2.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
