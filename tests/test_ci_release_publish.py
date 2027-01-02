"""Release order (REL-016) and recovery: GitHub Release, PyPI, crates.io, latest."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from ci import release_publish as rel

WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "auto-release.yml"
).read_text(encoding="utf-8")

VERSION = "5.0.0"
WHEEL = "running_process-5.0.0-cp310-abi3-win_amd64.whl"
WHEEL_2 = "running_process-5.0.0-cp310-abi3-win_arm64.whl"
SDIST = "running_process-5.0.0.tar.gz"
BINARY = "running-process-5.0.0-x86_64-unknown-linux-gnu.tar.gz"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class StoredFile:
    data: bytes


@dataclass
class StoredRelease:
    files: dict[str, StoredFile] = field(default_factory=dict)
    is_draft: bool = True
    target: str = ""


@dataclass
class FakeGitHub:
    """A release store that refuses what the real one must never be asked."""

    releases: dict[str, StoredRelease] = field(default_factory=dict)
    latest: str | None = None
    drop_after: list[int] = field(default_factory=list)  # files kept per failing upload
    sent: list[str] = field(default_factory=list)

    def find(self, tag: str) -> rel.Release | None:
        stored = self.releases.get(tag)
        if stored is None:
            return None
        assets = tuple(rel.Asset(name, sha(file.data)) for name, file in stored.files.items())
        return rel.Release(tag=tag, is_draft=stored.is_draft, files=rel.FileSet(assets))

    def latest_tag(self) -> str | None:
        return self.latest

    def create_draft(self, tag: str, title: str, notes: str, target: str) -> None:
        assert tag not in self.releases, "a second release for one tag"
        self.releases[tag] = StoredRelease(target=target)

    def _draft(self, tag: str) -> StoredRelease:
        stored = self.releases[tag]
        assert stored.is_draft, "a published release was changed"
        return stored

    def upload(self, tag: str, files: Sequence[Path]) -> bool:
        stored = self._draft(tag)
        keep = self.drop_after.pop(0) if self.drop_after else len(files)
        for path in files[:keep]:
            stored.files[path.name] = StoredFile(path.read_bytes())
            self.sent.append(path.name)
        return keep == len(files)

    def delete_asset(self, tag: str, name: str) -> None:
        del self._draft(tag).files[name]

    def download(self, tag: str, name: str) -> bytes:
        return self.releases[tag].files[name].data

    def publish(self, tag: str) -> None:
        self._draft(tag).is_draft = False

    def mark_latest(self, tag: str) -> None:
        assert not self.releases[tag].is_draft
        self.latest = tag


@dataclass
class FakeRegistries:
    pypi: rel.FileSet = field(default_factory=rel.FileSet)
    crates: tuple[str, ...] = ()

    def pypi_files(self, version: str) -> rel.FileSet:
        return self.pypi

    def published_crates(self, version: str) -> tuple[str, ...]:
        return self.crates


def held(name: str, sha256: str) -> rel.FileSet:
    return rel.FileSet((rel.Asset(name, sha256),))


@dataclass(frozen=True)
class Staged:
    upload: bool
    files: tuple[str, ...]


class ReleaseCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.github = FakeGitHub()
        self.registries = FakeRegistries()

    def build(self, name: str = "build", salt: bytes = b"") -> Path:
        folder = self.root / name
        folder.mkdir()
        for file in (WHEEL, WHEEL_2, SDIST, BINARY, "conpty-sidecar.sha256.toml"):
            (folder / file).write_bytes(file.encode() + salt)
        return folder

    def draft(self, folder: Path) -> None:
        candidate = rel.Candidate(VERSION, VERSION, "abc123")
        rel.create_draft(self.github, candidate, repo="o/r", folder=folder)

    def release(self) -> Path:
        folder = self.build()
        self.draft(folder)
        rel.publish(self.github, tag=VERSION)
        return folder

    def plan(self, *, dry_run: bool = False, tag: str = VERSION) -> rel.Plan:
        candidate = rel.Candidate(tag, VERSION, "abc123")
        return rel.make_plan(self.github, self.registries, candidate, dry_run=dry_run)

    def stage(self, folder: Path) -> Staged:
        dist = self.root / "dist"
        upload = rel.stage_pypi(self.registries, version=VERSION, folder=folder, dist=dist)
        return Staged(upload, tuple(sorted(path.name for path in dist.iterdir())))

    def complete_pypi(self, folder: Path) -> None:
        self.registries.pypi = rel.FileSet(
            tuple(rel.Asset(name, rel.sha256_of(folder / name)) for name in (WHEEL, WHEEL_2, SDIST))
        )


class PlanTests(ReleaseCase):
    def test_new_version_is_built_and_published(self):
        self.assertEqual(self.plan(), rel.Plan(rel.Mode.FULL, VERSION, "abc123"))

    def test_dry_run_never_publishes_whatever_is_there(self):
        self.release()
        self.registries.pypi = held(WHEEL, "other")
        self.assertEqual(self.plan(dry_run=True).mode, rel.Mode.DRY_RUN)

    def test_draft_from_a_failed_run_is_built_again(self):
        self.draft(self.build())
        self.assertEqual(self.plan().mode, rel.Mode.FULL)

    def test_release_without_registries_resumes_from_its_own_tag(self):
        self.release()
        self.assertEqual(self.plan(), rel.Plan(rel.Mode.RESUME, VERSION, VERSION))

    def test_release_under_the_other_tag_spelling_is_found(self):
        self.release()
        self.assertEqual(self.plan(tag=f"v{VERSION}").tag, VERSION)

    def test_partial_pypi_resumes(self):
        folder = self.release()
        self.registries.pypi = held(WHEEL, rel.sha256_of(folder / WHEEL))
        self.assertEqual(self.plan().mode, rel.Mode.RESUME)

    def test_partial_crates_resume(self):
        self.complete_pypi(self.release())
        self.registries.crates = rel.PUBLISH_ORDER[:2]
        self.assertEqual(self.plan().mode, rel.Mode.RESUME)

    def test_only_latest_missing_resumes(self):
        self.complete_pypi(self.release())
        self.registries.crates = rel.PUBLISH_ORDER
        self.github.latest = "4.9.0"
        self.assertEqual(self.plan().mode, rel.Mode.RESUME)

    def test_finished_release_is_refused(self):
        self.complete_pypi(self.release())
        self.registries.crates = rel.PUBLISH_ORDER
        for latest in (VERSION, "5.0.1"):
            self.github.latest = latest
            with self.assertRaisesRegex(rel.ReleaseError, "already published everywhere"):
                self.plan()

    def test_registry_files_without_a_release_are_refused(self):
        """4.10.21 to 4.10.23 are on crates.io only; a rebuild cannot match them."""
        for pypi, crates, where in (
            (held(SDIST, "x"), (), "PyPI"),
            (rel.FileSet(), rel.PUBLISH_ORDER, "crates.io"),
            (held(WHEEL, "x"), rel.PUBLISH_ORDER[:1], "PyPI and crates.io"),
        ):
            self.registries = FakeRegistries(pypi, crates)
            with self.assertRaisesRegex(rel.ReleaseError, f"already on {where}, .*next version"):
                self.plan()


class DraftTests(ReleaseCase):
    def test_release_is_public_but_not_latest_with_every_file(self):
        folder = self.release()
        stored = self.github.releases[VERSION]
        self.assertFalse(stored.is_draft)
        self.assertEqual(stored.target, "abc123")
        self.assertIsNone(self.github.latest)
        self.assertEqual(set(stored.files), {path.name for path in folder.iterdir()})

    def test_dropped_upload_sends_only_the_missing_files(self):
        self.github.drop_after = [2]
        self.draft(self.build())
        self.assertEqual(len(self.github.sent), len(set(self.github.sent)))
        self.assertEqual(len(self.github.sent), 6)

    def test_upload_that_never_finishes_fails_and_stays_a_draft(self):
        self.github.drop_after = [1, 0, 0]
        with self.assertRaisesRegex(rel.ReleaseError, "incomplete"):
            self.draft(self.build())
        with self.assertRaises(rel.ReleaseError):
            rel.publish(self.github, tag=VERSION)
        self.assertTrue(self.github.releases[VERSION].is_draft)

    def test_new_build_replaces_an_old_draft_completely(self):
        self.draft(self.build("old", salt=b"old"))
        self.github.releases[VERSION].files["stale.zip"] = StoredFile(b"stale")
        folder = self.build("new")
        self.draft(folder)
        self.assertEqual(
            self.github.releases[VERSION].files,
            {path.name: StoredFile(path.read_bytes()) for path in folder.iterdir()},
        )

    def test_published_release_accepts_the_same_files_only(self):
        folder = self.release()
        before = dict(self.github.releases[VERSION].files)
        self.draft(folder)
        with self.assertRaisesRegex(rel.ReleaseError, "already published with other files"):
            self.draft(self.build("other", salt=b"rebuilt"))
        self.assertEqual(self.github.releases[VERSION].files, before)

    def test_publish_refuses_files_that_do_not_match_the_list(self):
        for change in ("changed", "extra", "missing", "no list"):
            with self.subTest(change):
                self.github = FakeGitHub()
                shutil.rmtree(self.root / "build", ignore_errors=True)
                self.draft(self.build())
                files = self.github.releases[VERSION].files
                if change == "changed":
                    files[WHEEL] = StoredFile(b"tampered")
                elif change == "extra":
                    files["extra.whl"] = StoredFile(b"extra")
                elif change == "missing":
                    del files[WHEEL]
                else:
                    del files[rel.CHECKSUMS]
                with self.assertRaises(rel.ReleaseError):
                    rel.publish(self.github, tag=VERSION)
                self.assertTrue(self.github.releases[VERSION].is_draft)

    @unittest.skipUnless(shutil.which("sha256sum"), "needs sha256sum")
    def test_checksums_satisfy_sha256sum(self):
        """The old list named itself, so `sha256sum --check` always failed."""
        folder = self.build()
        rel.write_checksums(folder)
        check = ["sha256sum", "--check", "--strict", rel.CHECKSUMS]
        self.assertEqual(subprocess.run(check, cwd=folder, timeout=60).returncode, 0)
        (folder / WHEEL).write_bytes(b"tampered")
        self.assertNotEqual(subprocess.run(check, cwd=folder, timeout=60).returncode, 0)


class PypiTests(ReleaseCase):
    def test_all_wheels_and_the_sdist_go_to_an_empty_pypi(self):
        self.assertEqual(self.stage(self.release()), Staged(True, (WHEEL, WHEEL_2, SDIST)))

    def test_partial_pypi_gets_only_the_missing_files_of_the_release(self):
        folder = self.release()
        self.registries.pypi = held(WHEEL, rel.sha256_of(folder / WHEEL))
        self.assertEqual(self.stage(folder), Staged(True, (WHEEL_2, SDIST)))

    def test_complete_pypi_gets_nothing(self):
        folder = self.release()
        self.complete_pypi(folder)
        self.assertEqual(self.stage(folder), Staged(False, ()))

    def test_other_bytes_on_pypi_stop_the_release(self):
        folder = self.release()
        self.registries.pypi = held(WHEEL_2, "0" * 64)
        with self.assertRaisesRegex(rel.ReleaseError, "other bytes"):
            self.stage(folder)

    def test_release_without_sdist_stops(self):
        folder = self.release()
        (folder / SDIST).unlink()
        with self.assertRaisesRegex(rel.ReleaseError, "no sdist"):
            self.stage(folder)


class LatestTests(ReleaseCase):
    def test_latest_only_moves_forward(self):
        for tag, latest, expected in (
            ("4.10.24", "4.10.20", True),
            ("v4.10.24", "4.9.30", True),
            ("4.10.24", None, True),
            ("4.10.24", "4.10.24", False),
            ("4.10.24", "5.0.0", False),
            ("5.0.0rc1", "4.10.24", False),
        ):
            self.assertEqual(rel.should_be_latest(tag, latest), expected, (tag, latest))

    def test_mark_latest(self):
        self.release()
        self.github.latest = "4.9.0"
        rel.mark_latest(self.github, tag=VERSION)
        self.assertEqual(self.github.latest, VERSION)


class GhCliTests(unittest.TestCase):
    def find(self, returncode: int, stderr: str) -> rel.Release | None:
        done = rel.Captured(returncode, stdout="", stderr=stderr)
        with mock.patch.object(rel, "run_captured", return_value=done):
            return rel.GhCli().find(VERSION)

    def test_only_not_found_means_no_release(self):
        self.assertIsNone(self.find(1, "release not found"))
        with self.assertRaisesRegex(rel.ReleaseError, "HTTP 502"):
            self.find(1, "HTTP 502: Bad Gateway")

    def test_unfinished_asset_matches_nothing(self):
        release = rel.parse_release(
            '{"tagName":"5.0.0","isDraft":true,"assets":['
            '{"name":"a","state":"uploaded","digest":"sha256:aa"},'
            '{"name":"b","state":"starter","digest":"sha256:bb"},'
            '{"name":"c","state":"uploaded","digest":null}]}'
        )
        self.assertEqual(
            release.files.assets, (rel.Asset("a", "aa"), rel.Asset("b", ""), rel.Asset("c", ""))
        )

    def test_both_streams_and_the_exit_code_are_collected(self):
        code = "import sys; print('x' * 200_000); print('why', file=sys.stderr); sys.exit(3)"
        done = rel.run_captured([sys.executable, "-c", code], timeout=60)
        self.assertEqual(done, rel.Captured(3, stdout="x" * 200_000 + "\n", stderr="why\n"))

    def test_a_gh_that_hangs_is_a_failure(self):
        hangs = subprocess.TimeoutExpired(["gh"], 1)
        with mock.patch.object(subprocess, "run", side_effect=hangs):
            with self.assertRaisesRegex(rel.ReleaseError, "no answer"):
                rel.GhCli().find(VERSION)
            self.assertFalse(rel.GhCli().upload(VERSION, [Path("a")]))


class NeedsTests(unittest.TestCase):
    def test_only_success_lets_a_release_start(self):
        rel.require_needs('{"a":{"result":"success"},"b":{"result":"success"}}')
        for result in ("failure", "skipped", "cancelled"):
            with self.assertRaisesRegex(rel.ReleaseError, f"b: {result}"):
                rel.require_needs(f'{{"a":{{"result":"success"}},"b":{{"result":"{result}"}}}}')


class HttpTests(unittest.TestCase):
    def test_only_404_means_not_published(self):
        def failing(code: int) -> urllib.error.HTTPError:
            return urllib.error.HTTPError("u", code, "x", mock.MagicMock(), io.BytesIO())

        registries = rel.HttpRegistries(sleep=lambda _secs: None)
        with mock.patch("urllib.request.urlopen", side_effect=failing(404)):
            self.assertEqual(registries.pypi_files(VERSION), rel.FileSet())
            self.assertEqual(registries.published_crates(VERSION), ())
        with mock.patch("urllib.request.urlopen", side_effect=failing(503)) as opened:
            with self.assertRaisesRegex(rel.ReleaseError, "HTTP 503"):
                registries.pypi_files(VERSION)
            self.assertEqual(opened.call_count, rel.LIMITS.http_attempts)


def job(name: str) -> str:
    match = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", WORKFLOW)
    assert match, name
    return match[1]


def needs(name: str) -> list[str]:
    match = re.search(r"(?m)^    needs:\n((?:      - .*\n)+)", job(name))
    assert match, name
    return re.findall(r"- (.+)", match[1])


def steps(name: str) -> str:
    """A job's steps, without the comment that leads to the next job."""
    return re.sub(r"(?m)(?:^  #.*\n|^\n)+\Z", "", job(name).split("    steps:\n", 1)[1])


class WorkflowTests(unittest.TestCase):
    def test_release_notes_are_complete(self):
        notes = rel.NOTES.format(version=VERSION, repo="o/r")
        self.assertIn("pip install running-process==5.0.0\n", notes)
        self.assertIn(
            '-c "irm https://github.com/o/r/releases/latest/download/install.ps1 | iex"', notes
        )
        self.assertNotIn("{", notes)

    def test_every_path_goes_github_pypi_crates_latest(self):
        self.assertIn("publish-release", needs("publish"))
        self.assertIn("resume-release", needs("resume-pypi"))
        self.assertLessEqual({"publish", "resume-pypi"}, set(needs("publish-crates")))
        self.assertIn("publish-crates", needs("mark-latest"))

    def test_pypi_cannot_run_after_a_failed_or_skipped_release(self):
        for name in ("publish", "resume-release", "resume-pypi"):
            code = re.sub(r"#.*", "", job(name))
            self.assertNotRegex(code, r"\b(always|failure|cancelled)\s*\(", name)

    def test_the_release_starts_only_after_every_gate_and_build_succeeded(self):
        gates = {"preflight", "lint-release-gate", "native-shutdown", "native-spawn"}
        builds = set(re.findall(r"(?m)^  (build-[\w-]+):$", WORKFLOW))
        self.assertEqual(set(needs("resume-release")), gates)
        self.assertEqual(set(needs("publish-release")), gates | builds | {"sign-windows"})
        # `!cancelled()` ignores failures, so the first step has to check them.
        release = steps("publish-release")
        first = release[release.index("run: ") :]
        self.assertTrue(first.startswith("run: python3 ci/release_publish.py require-needs"))

    def test_pypi_gets_the_checked_files_of_the_release(self):
        body = steps("publish")
        self.assertEqual(body, steps("resume-pypi"))
        self.assertNotIn("download-artifact", body)
        order = [
            body.index("gh release download"),
            body.index("sha256sum --check --strict SHA256SUMS"),
            body.index("ci.wheel_abi_guard --release-dir release-files"),
            body.index("release_publish.py stage-pypi"),
            body.index("pypa/gh-action-pypi-publish"),
        ]
        self.assertEqual(order, sorted(order))

    def test_pypi_jobs_keep_oidc_and_cannot_write_to_the_repository(self):
        for name in ("publish", "resume-pypi"):
            self.assertIn("environment: pypi\n", job(name))
            self.assertIn("contents: read\n      id-token: write\n", job(name))

    def test_crates_need_a_pypi_job_that_succeeded(self):
        """A skipped PyPI job let 4.10.21 to 4.10.23 reach crates.io alone."""
        body = job("publish-crates")
        self.assertNotIn("'skipped'", body)
        self.assertIn(
            "(needs.publish.result == 'success' || needs.resume-pypi.result == 'success')",
            body,
        )

    def test_crates_take_the_sidecar_hashes_from_the_release(self):
        body = job("publish-crates")
        self.assertIn("--pattern conpty-sidecar.sha256.toml", body)
        self.assertNotIn("download-artifact", body)
        self.assertLess(body.index("sha256sum --check"), body.index("render_conpty_sidecar"))

    def test_a_resumed_release_builds_nothing(self):
        for name in re.findall(r"(?m)^  (build-[\w-]+):$", WORKFLOW):
            self.assertIn("if: needs.preflight.outputs.mode != 'resume'\n", job(name), name)
        self.assertIn("needs.build-binaries.result == 'success'", job("sign-windows"))

    def test_only_a_full_run_creates_a_release(self):
        self.assertIn("needs.preflight.outputs.mode == 'full' }}\n", job("publish-release"))
        self.assertIn("if: needs.preflight.outputs.mode == 'resume'\n", job("resume-release"))
        self.assertEqual({mode.value for mode in rel.Mode}, {"full", "resume", "dry-run"})

    def test_the_workflow_reads_the_outputs_that_the_steps_write(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "out"
            with mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}):
                plan = ["plan", "--tag", VERSION, "--version", VERSION, "--checkout-ref", "abc"]
                code = rel.main(plan, github=FakeGitHub(), registries=FakeRegistries())
            written = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(code, 0)
        self.assertEqual(written, {"mode": "full", "release-tag": VERSION, "checkout-ref": "abc"})
        read = set(re.findall(r"steps\.plan\.outputs\.([\w-]+)", WORKFLOW))
        self.assertEqual(read, set(written))

    def test_latest_moves_only_in_the_last_job(self):
        self.assertEqual(WORKFLOW.count("release_publish.py mark-latest"), 1)
        self.assertIn("release_publish.py mark-latest", job("mark-latest"))
        self.assertNotIn("softprops/action-gh-release", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
