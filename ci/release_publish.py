"""Publish a release in one order: GitHub Release, PyPI, crates.io, then "latest".

The files on the GitHub Release are the release. The registries get copies of
them, so a retry never mixes two builds. ``auto-release.yml`` runs one
subcommand per step; ``docs/RELEASING.md`` explains the order and the recovery.

Needs only the standard library and an authenticated ``gh`` that finds the
repository (``GH_TOKEN`` and ``GH_REPO``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol, TypedDict, cast

CHECKSUMS = "SHA256SUMS"
USER_AGENT = "running-process-release (github.com/zackees/running-process)"


@dataclass(frozen=True)
class Limits:
    upload_attempts: int = 3
    http_attempts: int = 3
    # About 50 MB per release. Three uploads fit in the release job's 30 minutes.
    gh_timeout_secs: int = 480


LIMITS = Limits()

# Dependency order, not preference: `cargo publish` resolves every dependency
# from the registry. Platform has an optional dependency on protocol (#1202),
# the probe reads the platform facade (#974), `running-process` has the probe
# behind a feature, and the probe daemon needs both.
PUBLISH_ORDER = (
    "running-process-protocol",
    "running-process-platform-internal",
    "running-process-probe",
    "running-process",
    "running-process-probe-daemon",
    "running-process-py",
)

INSTALL_PS1 = "irm https://github.com/{repo}/releases/latest/download/install.ps1 | iex"
NOTES = f"""\
## Install (Python package)

```bash
pip install running-process=={{version}}
```

## Install (standalone `runpm` / `running-process-daemon` binaries)

```bash
curl -LsSf https://github.com/{{repo}}/releases/latest/download/install.sh | sh
```

```powershell
powershell -ExecutionPolicy Bypass -c "{INSTALL_PS1}"
```
"""


class ReleaseError(RuntimeError):
    """The release cannot continue; the message says what to do."""


class Command(Enum):
    """The steps of the workflow, one subcommand each."""

    PLAN = "plan"
    REQUIRE_NEEDS = "require-needs"
    CREATE_DRAFT = "create-draft"
    PUBLISH = "publish"
    STAGE_PYPI = "stage-pypi"
    MARK_LATEST = "mark-latest"
    CRATES = "crates"


class Mode(Enum):
    """What a run has to do. The workflow's job conditions compare these values."""

    FULL = "full"  # nothing is published: build, then publish everywhere
    RESUME = "resume"  # the GitHub Release is public: copy its files to the registries
    DRY_RUN = "dry-run"  # build everything, publish nothing


@dataclass(frozen=True)
class Asset:
    name: str
    sha256: str  # empty while GitHub has no digest, which never matches a file


@dataclass(frozen=True)
class FileSet:
    """The files that one place holds: a folder, a release, a registry or a list."""

    assets: tuple[Asset, ...] = ()

    def names(self) -> tuple[str, ...]:
        return tuple(asset.name for asset in self.assets)

    def sha256(self, name: str) -> str | None:
        """None when there is no such file."""
        return next((asset.sha256 for asset in self.assets if asset.name == name), None)

    def without(self, name: str) -> FileSet:
        return FileSet(tuple(asset for asset in self.assets if asset.name != name))


@dataclass(frozen=True)
class Release:
    tag: str
    is_draft: bool
    files: FileSet


@dataclass(frozen=True)
class Candidate:
    """What this run wants to release."""

    tag: str
    version: str
    commit: str  # what the jobs check out, and where a new tag goes


@dataclass(frozen=True)
class Plan:
    mode: Mode
    tag: str
    checkout_ref: str


@dataclass(frozen=True)
class Captured:
    returncode: int
    stdout: str
    stderr: str


def run_captured(command: Sequence[str], *, timeout: float) -> Captured:
    """Run a command and collect its output in temporary files.

    Unlike a pipe, a file never fills up, and a process that the command leaves
    behind cannot keep us waiting. ``running_process`` does this too, but it is
    not installed on the runners that publish it.
    """
    with (
        tempfile.TemporaryFile("w+", encoding="utf-8") as out,
        tempfile.TemporaryFile("w+", encoding="utf-8") as err,
    ):
        done = subprocess.run(command, stdout=out, stderr=err, check=False, timeout=timeout)
        out.seek(0)
        err.seek(0)
        return Captured(done.returncode, stdout=out.read(), stderr=err.read())


class GitHub(Protocol):
    """The few GitHub calls a release needs."""

    def find(self, tag: str) -> Release | None: ...
    def latest_tag(self) -> str | None: ...
    def create_draft(self, tag: str, title: str, notes: str, target: str) -> None: ...
    def upload(self, tag: str, files: Sequence[Path]) -> bool: ...
    def delete_asset(self, tag: str, name: str) -> None: ...
    def download(self, tag: str, name: str) -> bytes: ...
    def publish(self, tag: str) -> None: ...
    def mark_latest(self, tag: str) -> None: ...


class GhCli:
    """``GitHub`` through the ``gh`` command."""

    def _run(self, *args: str) -> Captured:
        try:
            return run_captured(["gh", "release", *args], timeout=LIMITS.gh_timeout_secs)
        except subprocess.TimeoutExpired:
            reason = f"no answer within {LIMITS.gh_timeout_secs} s"
            return Captured(1, stdout="", stderr=reason)

    def _require(self, *args: str) -> str:
        done = self._run(*args)
        if done.returncode != 0:
            raise ReleaseError(f"gh release {args[0]} failed: {done.stderr.strip()}")
        return done.stdout

    def _view(self, *args: str) -> str | None:
        """Only "not found" means none. Any other failure must stop the release."""
        done = self._run("view", *args)
        if done.returncode == 0:
            return done.stdout
        if "release not found" in done.stderr.lower():
            return None
        raise ReleaseError(f"cannot read the GitHub Release: {done.stderr.strip()}")

    def find(self, tag: str) -> Release | None:
        raw = self._view(tag, "--json", "tagName,isDraft,assets")
        return None if raw is None else parse_release(raw)

    def latest_tag(self) -> str | None:
        raw = self._view("--json", "tagName")
        return None if raw is None else parse_tag(raw)

    def create_draft(self, tag: str, title: str, notes: str, target: str) -> None:
        self._require(
            "create", tag, "--draft", "--title", title, "--notes", notes, "--target", target
        )

    def upload(self, tag: str, files: Sequence[Path]) -> bool:
        done = self._run("upload", tag, "--clobber", *(str(path) for path in files))
        if done.returncode != 0:
            print(f"upload failed: {done.stderr.strip()}", flush=True)
        return done.returncode == 0

    def delete_asset(self, tag: str, name: str) -> None:
        self._require("delete-asset", tag, name, "--yes")

    def download(self, tag: str, name: str) -> bytes:
        with tempfile.TemporaryDirectory() as folder:
            self._require("download", tag, "--pattern", name, "--dir", folder)
            return (Path(folder) / name).read_bytes()

    def publish(self, tag: str) -> None:
        self._require("edit", tag, "--draft=false", "--latest=false")

    def mark_latest(self, tag: str) -> None:
        self._require("edit", tag, "--latest")


def head_commit() -> str:
    done = run_captured(["git", "rev-parse", "HEAD"], timeout=30)
    if done.returncode != 0:
        raise ReleaseError(f"git rev-parse HEAD failed: {done.stderr.strip()}")
    return done.stdout.strip()


class _AssetJson(TypedDict):
    name: str
    state: str
    digest: str | None


class _ReleaseJson(TypedDict):
    tagName: str
    isDraft: bool
    assets: list[_AssetJson]


class _TagJson(TypedDict):
    tagName: str


class _DigestsJson(TypedDict):
    sha256: str


class _PypiFileJson(TypedDict):
    filename: str
    digests: _DigestsJson


class _PypiJson(TypedDict):
    urls: list[_PypiFileJson]


class _NeedJson(TypedDict):
    result: str


def parse_tag(raw: str) -> str:
    data = cast(_TagJson, json.loads(raw))
    return data["tagName"]


def parse_asset(row: _AssetJson) -> Asset:
    algorithm, _, digest = (row["digest"] or "").partition(":")
    complete = row["state"] == "uploaded" and algorithm == "sha256"
    return Asset(name=row["name"], sha256=digest if complete else "")


def parse_release(raw: str) -> Release:
    data = cast(_ReleaseJson, json.loads(raw))
    return Release(
        tag=data["tagName"],
        is_draft=data["isDraft"],
        files=FileSet(tuple(parse_asset(row) for row in data["assets"])),
    )


def parse_pypi_files(raw: bytes) -> FileSet:
    data = cast(_PypiJson, json.loads(raw))
    return FileSet(tuple(Asset(row["filename"], row["digests"]["sha256"]) for row in data["urls"]))


def parse_unsuccessful_needs(raw: str) -> tuple[str, ...]:
    """The jobs in GitHub's ``needs`` context that did not succeed."""
    data = cast(dict[str, _NeedJson], json.loads(raw))
    return tuple(
        f"{name}: {need['result']}" for name, need in data.items() if need["result"] != "success"
    )


# ── Registries ───────────────────────────────────────────────────────────────


class Registries(Protocol):
    def pypi_files(self, version: str) -> FileSet: ...
    def published_crates(self, version: str) -> tuple[str, ...]: ...


class HttpRegistries:
    """``Registries`` over HTTPS. Only 404 means "not published"."""

    def __init__(self, sleep: Callable[[float], None] = time.sleep) -> None:
        self._sleep = sleep

    def _get(self, url: str) -> bytes | None:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        for attempt in range(1, LIMITS.http_attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    return bytes(response.read())
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return None
                problem = f"HTTP {error.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                problem = str(error)
            if attempt < LIMITS.http_attempts:
                self._sleep(5.0 * attempt)
                continue
            raise ReleaseError(f"{url}: {problem}")
        raise AssertionError("unreachable")

    def pypi_files(self, version: str) -> FileSet:
        raw = self._get(f"https://pypi.org/pypi/running-process/{version}/json")
        return FileSet() if raw is None else parse_pypi_files(raw)

    def published_crates(self, version: str) -> tuple[str, ...]:
        return tuple(
            crate
            for crate in PUBLISH_ORDER
            if self._get(f"https://crates.io/api/v1/crates/{crate}/{version}") is not None
        )


# ── Decisions ────────────────────────────────────────────────────────────────


def version_key(text: str) -> tuple[int, ...] | None:
    """Sort key of a plain release version, or None for anything else."""
    plain = text.removeprefix("v")
    if re.fullmatch(r"\d+(\.\d+)*", plain) is None:
        return None
    return tuple(int(part) for part in plain.split("."))


def should_be_latest(tag: str, latest: str | None) -> bool:
    """A recovered old version or a pre-release must not replace a newer one."""
    mine = version_key(tag)
    if mine is None:
        return False
    current = None if latest is None else version_key(latest)
    return current is None or mine > current


def python_files(names: Sequence[str], version: str) -> tuple[str, ...]:
    """The files of a release that belong on PyPI: every wheel and the sdist."""
    sdist = f"running_process-{version}.tar.gz"
    return tuple(sorted(name for name in names if name.endswith(".whl") or name == sdist))


def make_plan(
    github: GitHub, registries: Registries, candidate: Candidate, *, dry_run: bool
) -> Plan:
    tag, version = candidate.tag, candidate.version
    if dry_run:
        return Plan(Mode.DRY_RUN, tag, candidate.commit)

    found = [github.find(name) for name in dict.fromkeys((tag, version, f"v{version}"))]
    public = [release for release in found if release is not None and not release.is_draft]
    pypi = registries.pypi_files(version).names()
    crates = registries.published_crates(version)

    if not public:
        if pypi or crates:
            where = [*(["PyPI"] if pypi else []), *(["crates.io"] if crates else [])]
            raise ReleaseError(
                f"{version} is already on {' and '.join(where)}, but it has no GitHub Release. "
                "A new build has other bytes, and its ConPTY sidecars would not match the "
                "hashes inside the published packages. Release the next version instead."
            )
        return Plan(Mode.FULL, tag, candidate.commit)

    release = public[0]
    expected = python_files(release.files.names(), version)
    registries_done = set(expected) <= set(pypi) and set(crates) == set(PUBLISH_ORDER)
    if registries_done and not should_be_latest(release.tag, github.latest_tag()):
        raise ReleaseError(f"{release.tag} is already published everywhere")
    return Plan(Mode.RESUME, release.tag, release.tag)


# ── Files and checksums ──────────────────────────────────────────────────────


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def files_in(folder: Path) -> FileSet:
    paths = sorted(path for path in folder.iterdir() if path.is_file())
    return FileSet(tuple(Asset(path.name, sha256_of(path)) for path in paths))


def write_checksums(folder: Path) -> None:
    """List every file but the list itself, in the format of ``sha256sum``."""
    target = folder / CHECKSUMS
    target.unlink(missing_ok=True)
    assets = files_in(folder).assets
    if not assets:
        raise ReleaseError(f"no files to release in {folder}")
    target.write_text(
        "".join(f"{asset.sha256}  {asset.name}\n" for asset in assets),
        encoding="utf-8",
        newline="\n",
    )


def parse_checksums(text: str) -> FileSet:
    result: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](\S.*)", line)
        if match is None:
            raise ReleaseError(f"bad line in {CHECKSUMS}: {line!r}")
        result[match[2]] = match[1]
    if not result:
        raise ReleaseError(f"{CHECKSUMS} is empty")
    return FileSet(tuple(Asset(name, digest) for name, digest in result.items()))


def differences(expected: FileSet, actual: FileSet) -> list[str]:
    """Names that are missing, unexpected, or have other bytes."""
    names = {*expected.names(), *actual.names()}
    return sorted(name for name in names if expected.sha256(name) != actual.sha256(name))


# ── Steps ────────────────────────────────────────────────────────────────────


def _require_release(github: GitHub, tag: str) -> Release:
    release = github.find(tag)
    if release is None:
        raise ReleaseError(f"GitHub has no release for {tag}")
    return release


def require_needs(raw: str) -> None:
    """Every job in GitHub's ``needs`` context must have succeeded."""
    bad = parse_unsuccessful_needs(raw)
    if bad:
        raise ReleaseError(f"nothing is published, because of {', '.join(bad)}")


def create_draft(github: GitHub, candidate: Candidate, *, repo: str, folder: Path) -> None:
    """Make the draft for the candidate's tag hold exactly the files in ``folder``.

    A published release is never changed: the same files pass, others fail.
    """
    tag, version = candidate.tag, candidate.version
    write_checksums(folder)
    wanted = files_in(folder)
    release = github.find(tag)
    if release is not None and not release.is_draft:
        other = differences(wanted, release.files)
        if other:
            raise ReleaseError(
                f"{tag} is already published with other files: {', '.join(other)}. "
                "Nothing was changed."
            )
        print(f"{tag} is already published with the same files")
        return
    if release is None:
        notes = NOTES.format(version=version, repo=repo)
        github.create_draft(tag, f"running-process {version}", notes, candidate.commit)

    for _ in range(LIMITS.upload_attempts):
        present = _require_release(github, tag).files
        for name in sorted(set(present.names()) - set(wanted.names())):
            github.delete_asset(tag, name)
        missing = [
            asset.name for asset in wanted.assets if present.sha256(asset.name) != asset.sha256
        ]
        if not missing:
            print(f"draft {tag} holds all {len(wanted.assets)} files")
            return
        print(f"sending {len(missing)} of {len(wanted.assets)} files to {tag}", flush=True)
        github.upload(tag, [folder / name for name in missing])
    left = differences(wanted, _require_release(github, tag).files)
    if left:
        raise ReleaseError(f"draft {tag} is incomplete: {', '.join(left)}")


def publish(github: GitHub, *, tag: str) -> None:
    """Make the release public, but not "latest", once all its files are there."""
    release = _require_release(github, tag)
    if CHECKSUMS not in release.files.names():
        raise ReleaseError(f"{tag} has no {CHECKSUMS}")
    expected = parse_checksums(github.download(tag, CHECKSUMS).decode("utf-8"))
    wrong = differences(expected, release.files.without(CHECKSUMS))
    if wrong:
        raise ReleaseError(f"{tag} does not match its {CHECKSUMS}: {', '.join(wrong)}")
    if release.is_draft:
        github.publish(tag)
    print(f"{tag} is public with {len(expected.assets)} verified files")


def stage_pypi(registries: Registries, *, version: str, folder: Path, dist: Path) -> bool:
    """Copy the release's files that PyPI lacks to ``dist``. True if there are any.

    PyPI never replaces a file, so a file that it holds with other bytes means
    that this version cannot be finished.
    """
    files = python_files(tuple(path.name for path in folder.iterdir()), version)
    if f"running_process-{version}.tar.gz" not in files:
        raise ReleaseError(f"the release has no sdist for {version}")
    published = registries.pypi_files(version)
    dist.mkdir(parents=True, exist_ok=True)
    staged = False
    for name in files:
        there = published.sha256(name)
        if there is None:
            shutil.copy2(folder / name, dist / name)
            staged = True
        elif there != sha256_of(folder / name):
            raise ReleaseError(f"PyPI already has {name} with other bytes")
        else:
            print(f"{name}: already on PyPI")
    return staged


def mark_latest(github: GitHub, *, tag: str) -> None:
    latest = github.latest_tag()
    if should_be_latest(tag, latest):
        github.mark_latest(tag)
        print(f"{tag} is now the latest release")
    else:
        print(f"{tag} stays behind the latest release, {latest}")


# ── Command line ─────────────────────────────────────────────────────────────


def write_outputs(**values: str) -> None:
    lines = "".join(f"{name.replace('_', '-')}={value}\n" for name, value in values.items())
    print(lines, end="")
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(lines)


def write_plan(plan: Plan) -> None:  # pyrighter: edge
    write_outputs(mode=plan.mode.value, release_tag=plan.tag, checkout_ref=plan.checkout_ref)


def _parser() -> argparse.ArgumentParser:  # pyrighter: edge
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    plan = commands.add_parser(Command.PLAN.value, help="decide what this run has to do")
    plan.add_argument("--tag", required=True)
    plan.add_argument("--version", required=True)
    plan.add_argument("--checkout-ref", required=True)
    plan.add_argument("--dry-run", default="", help="'true' for a dry run")

    draft = commands.add_parser(
        Command.CREATE_DRAFT.value, help="upload the files to a draft release"
    )
    draft.add_argument("--tag", required=True)
    draft.add_argument("--version", required=True)
    draft.add_argument("--repo", required=True)
    draft.add_argument("--dir", type=Path, required=True)

    commands.add_parser(Command.REQUIRE_NEEDS.value, help="check the results in NEEDS_JSON")

    public = commands.add_parser(Command.PUBLISH.value, help="check the release and make it public")
    public.add_argument("--tag", required=True)

    pypi = commands.add_parser(Command.STAGE_PYPI.value, help="collect the files that PyPI lacks")
    pypi.add_argument("--version", required=True)
    pypi.add_argument("--dir", type=Path, required=True)
    pypi.add_argument("--dist", type=Path, required=True)

    latest = commands.add_parser(Command.MARK_LATEST.value, help="make the release the latest one")
    latest.add_argument("--tag", required=True)

    commands.add_parser(Command.CRATES.value, help="print the crates in publishing order")
    return parser


def run(args: argparse.Namespace, github: GitHub, registries: Registries) -> None:
    command = Command(args.command)
    if command is Command.PLAN:
        candidate = Candidate(args.tag, args.version, args.checkout_ref)
        plan = make_plan(github, registries, candidate, dry_run=args.dry_run == "true")
        write_plan(plan)
    elif command is Command.REQUIRE_NEEDS:
        require_needs(os.environ["NEEDS_JSON"])
    elif command is Command.CREATE_DRAFT:
        candidate = Candidate(args.tag, args.version, head_commit())
        create_draft(github, candidate, repo=args.repo, folder=args.dir)
    elif command is Command.PUBLISH:
        publish(github, tag=args.tag)
    elif command is Command.STAGE_PYPI:
        staged = stage_pypi(registries, version=args.version, folder=args.dir, dist=args.dist)
        write_outputs(upload="true" if staged else "false")
    elif command is Command.MARK_LATEST:
        mark_latest(github, tag=args.tag)
    else:
        print("\n".join(PUBLISH_ORDER))


def main(
    argv: list[str] | None = None,
    *,
    github: GitHub | None = None,
    registries: Registries | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        run(args, github or GhCli(), registries or HttpRegistries())
    except ReleaseError as error:
        print(f"::error::{error}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
