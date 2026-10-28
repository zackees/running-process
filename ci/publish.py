#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import tomllib

ROOT = Path(__file__).resolve().parent.parent


def _cargo_command(*args: str) -> list[str]:
    """Local copy of ci.soldr.cargo_command — this script runs via
    `uv run --script` (PEP 723), which doesn't put `ci/` on sys.path
    as a package, so a `from ci.soldr import ...` would fail at import.
    Fail if Soldr is unavailable; never invoke an unmanaged Cargo.
    """
    return ["soldr", "cargo", *args]


DIST_DIR = ROOT / "dist"
EVIDENCE_ROOT = Path(tempfile.gettempdir())
RAW_FAILURE_SCAN_LIMIT = 16 * 1024 * 1024
WORKFLOWS = {
    "linux-x86-build.yml": "wheels-linux-x86",
    "linux-arm-build.yml": "wheels-linux-arm",
    "windows-x86-build.yml": "wheels-windows-x86",
    "windows-arm-build.yml": "wheels-windows-arm",
    "macos-x86-build.yml": "wheels-macos-x86",
    "macos-arm-build.yml": "wheels-macos-arm",
}
# Publish Rust crates in dependency order so crates.io can resolve each local
# path dependency by version when the next crate is packaged.
#
# Wave 7 of #165: post-consolidation crate set. `running-process-proto`,
# `-client`, `-daemon`, `daemon-trampoline` are gone -- their code now lives
# inside `running-process`. Only the mono crate and the PyO3 binding remain.
PUBLISHABLE_CRATES = [
    "running-process",
    "running-process-py",
]

EXPECTED_ARTIFACT_GLOBS = (
    "{name}-{version}.tar.gz",
    "{name}-{version}-*linux*_x86_64.whl",
    "{name}-{version}-*linux*_aarch64.whl",
    "{name}-{version}-*-win_amd64.whl",
    "{name}-{version}-*-win_arm64.whl",
    "{name}-{version}-*-macosx*_x86_64.whl",
    "{name}-{version}-*-macosx*_arm64.whl",
)


def evidence_directory(prefix: str) -> Path:
    root = EVIDENCE_ROOT.resolve()
    if root == ROOT.resolve() or root.is_relative_to(ROOT.resolve()):
        raise SystemExit("release evidence directory must be outside the checkout")
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    log(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd, check=True, **kwargs)


def _captured_text_kwargs() -> dict[str, Any]:
    return {
        "capture_output": True,
        "text": True,
        "errors": "replace",
    }


def run_capture(cmd: list[str], *, timeout: float | None = None) -> str:
    kwargs = _captured_text_kwargs()
    if timeout is not None:
        kwargs["timeout"] = timeout
    result: subprocess.CompletedProcess[str] = run(cmd, **kwargs)
    return result.stdout.strip()


def run_capture_allow_failure(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, **_captured_text_kwargs())


def read_project_meta(root: Path = ROOT) -> tuple[str, str]:
    with open(root / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    project = data["project"]
    return project["name"], project["version"]


def detect_repo() -> str:
    url = run_capture(["git", "remote", "get-url", "origin"])
    if url.startswith("git@"):
        url = url.split(":", 1)[1]
    elif "github.com/" in url:
        url = url.split("github.com/", 1)[1]
    return url.removesuffix(".git")


def existing_pypi_files(name: str, version: str) -> dict[str, str] | None:
    url = f"https://pypi.org/pypi/{name}/json"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    release = data.get("releases", {}).get(version)
    if release is None:
        return None
    result: dict[str, str] = {}
    for item in release:
        filename = item.get("filename")
        digest = item.get("digests", {}).get("sha256")
        if (
            not isinstance(filename, str)
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise SystemExit("PyPI returned an artifact without a valid SHA-256 digest")
        if filename in result:
            raise SystemExit(f"PyPI returned a duplicate artifact filename: {filename}")
        result[filename] = digest
    return result


def ensure_clean_and_pushed() -> tuple[str, str]:
    dirty = run_capture(["git", "status", "--porcelain"])
    if dirty:
        raise SystemExit(f"working tree is dirty:\n{dirty}")
    local_sha = run_capture(["git", "rev-parse", "HEAD"])
    remote_sha = run_capture(["git", "rev-parse", "@{u}"])
    branch = run_capture(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if local_sha != remote_sha:
        raise SystemExit(
            f"local HEAD {local_sha[:12]} differs from upstream {remote_sha[:12]}; push first"
        )
    if branch == "HEAD" or not branch:
        raise SystemExit("release requires an attached branch")
    return branch, local_sha


def check_release_source(source: Path, sha: str) -> None:
    head = run_capture(["git", "-C", str(source), "rev-parse", "HEAD"])
    dirty = run_capture(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=all"]
    )
    if head != sha or dirty:
        raise SystemExit("isolated release source changed after selection")


def prepare_release_source(sha: str) -> Path:
    evidence = evidence_directory("running-process-release-source-")
    source = evidence / "source"
    log(f"Release source evidence: {source}")
    run(["git", "worktree", "add", "--detach", str(source), sha], cwd=ROOT)
    check_release_source(source, sha)
    return source


def trigger(repo: str, workflow_file: str, branch: str) -> int:
    response = run_capture(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repo}/actions/workflows/{workflow_file}/dispatches",
            "-f",
            f"ref={branch}",
            "-F",
            "return_run_details=true",
            "-f",
            "inputs[build-mode]=release",
        ]
    )
    try:
        run_id = json.loads(response)["workflow_run_id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"{workflow_file} dispatch did not return a workflow run ID") from exc
    if type(run_id) is not int or run_id <= 0:
        raise SystemExit(f"{workflow_file} dispatch returned an invalid workflow run ID")
    return run_id


def verified_run(
    repo: str, workflow_file: str, run_id: int, branch: str, sha: str
) -> dict[str, Any]:
    state = json.loads(run_capture(["gh", "api", f"repos/{repo}/actions/runs/{run_id}"]))
    expected_path = f".github/workflows/{workflow_file}"
    repo_name = state.get("repository", {}).get("full_name", "")
    head_repo_name = state.get("head_repository", {}).get("full_name", "")
    if (
        state.get("id") != run_id
        or state.get("head_sha") != sha
        or state.get("head_branch") != branch
        or state.get("event") != "workflow_dispatch"
        or str(state.get("path", "")).split("@", 1)[0] != expected_path
        or repo_name.casefold() != repo.casefold()
        or head_repo_name.casefold() != repo.casefold()
        or type(state.get("run_attempt")) is not int
        or state["run_attempt"] < 1
    ):
        raise SystemExit(f"workflow run provenance mismatch: {workflow_file} run {run_id}")
    return state


def wait_for_run(
    repo: str, workflow_file: str, run_id: int, branch: str, sha: str
) -> dict[str, Any]:
    """Observe the exact dispatched run without treating watcher failure as run failure."""
    started = time.monotonic()
    state = verified_run(repo, workflow_file, run_id, branch, sha)
    if state.get("status") != "completed":
        evidence = evidence_directory("running-process-release-watch-")
        watch_log = evidence / "watch.log"
        log(f"Run watcher evidence: {watch_log}")
        with watch_log.open("xb") as stream:
            try:
                watched = subprocess.run(
                    [
                        "gh",
                        "run",
                        "watch",
                        str(run_id),
                        "--repo",
                        repo,
                        "--exit-status",
                        "--compact",
                        "--interval",
                        "60",
                    ],
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    timeout=6 * 60 * 60,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise SystemExit(
                    f"workflow observation timed out; run {run_id} may still be active"
                ) from exc
        state = verified_run(repo, workflow_file, run_id, branch, sha)
        if state.get("status") != "completed":
            raise SystemExit(
                f"workflow watcher ended ({watched.returncode}); run {run_id} may still be active"
            )
    if state.get("conclusion") != "success":
        display_failure_logs(repo, run_id, workflow_file)
        raise SystemExit(
            f"remote build failed: {state.get('conclusion')} "
            f"https://github.com/{repo}/actions/runs/{run_id}"
        )
    if state["run_attempt"] != 1:
        raise SystemExit(f"cannot bind artifacts to a rerun attempt: {workflow_file} run {run_id}")
    log(f"  {workflow_file} completed in {int(time.monotonic() - started)}s")
    return state


def failed_job_ids(repo: str, run_id: int) -> list[int]:
    """Read every job through small pages; reject partial or changing listings."""
    ids: set[int] = set()
    failures: list[int] = []
    expected: int | None = None
    deadline = time.monotonic() + 120
    for page in range(1, 1001):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("jobs listing exceeded observation deadline")
        raw = run_capture(
            [
                "gh",
                "api",
                f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=30&page={page}",
                "--jq",
                "{total_count, jobs: [.jobs[] | {id, status, conclusion}]}",
            ],
            timeout=min(30, remaining),
        )
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError("invalid jobs response")
        total = response.get("total_count")
        jobs = response.get("jobs")
        if type(total) is not int or total < 0 or not isinstance(jobs, list):
            raise ValueError("invalid jobs page")
        if expected is None:
            expected = total
        if expected != total or len(jobs) > 30:
            raise ValueError("inconsistent jobs page")
        for job in jobs:
            if not isinstance(job, dict):
                raise ValueError("invalid job record")
            job_id = job.get("id")
            if type(job_id) is not int or job_id <= 0 or job_id in ids:
                raise ValueError("duplicate or invalid job ID")
            if job.get("status") != "completed" or not isinstance(job.get("conclusion"), str):
                raise ValueError("job listing includes nonterminal or unknown status")
            ids.add(job_id)
            if job.get("conclusion") in {
                "failure",
                "timed_out",
                "cancelled",
                "action_required",
                "startup_failure",
            }:
                failures.append(job_id)
        if len(ids) == total:
            return failures
        if not jobs or len(ids) > total:
            raise ValueError("incomplete jobs listing")
    raise ValueError("jobs listing exceeds page limit")


def clean_diagnostic(data: bytes, limit: int = 1024, *, tail: bool = False) -> str:
    text = data.decode("utf-8", errors="replace")
    text = "".join(
        c
        if c in "\n\t"
        or (ord(c) >= 32 and ord(c) not in range(127, 160) and unicodedata.category(c) != "Cf")
        else "?"
        for c in text
    )
    encoded = text.encode("utf-8")
    return (encoded[-limit:] if tail else encoded[:limit]).decode("utf-8", errors="ignore")


def log_failure_excerpt(path: Path, label: str) -> None:
    """Print at most 1 KiB from both ends of a retained bounded report."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size <= 1024:
            text = clean_diagnostic(stream.read(1024))
        else:
            start = clean_diagnostic(stream.read(700), limit=700)
            stream.seek(-256, os.SEEK_END)
            end = clean_diagnostic(stream.read(256), limit=256, tail=True)
            text = start + "\n... omitted ...\n" + end
    log(f"  {label}: {path}" + (" (excerpt truncated)" if size > 1024 else ""))
    if text:
        log(text)


def log_raw_failure_summary(path: Path, label: str) -> None:
    """Surface a few possible failure signals while retaining the entire raw log."""
    markers = (
        b"error",
        b"failed",
        b"failure",
        b"panic",
        b"traceback",
        b"fatal",
        b"warning",
        b"exception",
    )
    hits: list[bytes] = []
    previous = b""
    scanned = 0
    with path.open("rb") as stream:
        while scanned < RAW_FAILURE_SCAN_LIMIT:
            chunk = stream.readline(min(4096, RAW_FAILURE_SCAN_LIMIT - scanned))
            if not chunk:
                break
            scanned += len(chunk)
            probe = previous + chunk
            lower = probe.lower()
            positions = [lower.find(marker) for marker in markers if marker in lower]
            if positions:
                start = max(0, min(positions) - 128)
                hits.append(probe[start : start + 480])
                if len(hits) == 2:
                    break
            previous = chunk[-32:]
    if not hits:
        scope = " (scan limited)" if path.stat().st_size > scanned else ""
        log(f"  {label}: no recognized failure signals{scope}; showing an excerpt")
        log_failure_excerpt(path, label)
        return
    incomplete = "scan incomplete; " if path.stat().st_size > scanned else ""
    log(f"  {label}: {path} (possible failure signals; {incomplete}full log retained)")
    log(clean_diagnostic(b"\n...\n".join(hits)))


def display_failure_logs(repo: str, run_id: int, workflow_file: str) -> None:
    """Use the bounded clud tool when available, otherwise retain exact job logs."""
    evidence: Path | None = None
    try:
        evidence = evidence_directory("running-process-release-logs-")
        jobs = failed_job_ids(repo, run_id)
        if not jobs:
            log(f"  {workflow_file}: no failed job log was available")
            return
        if len(jobs) > 8:
            log(f"  {workflow_file}: showing 8 of {len(jobs)} failed jobs")
        clud = shutil.which("clud") if sys.platform not in {"win32", "darwin"} else None
        for job_id in jobs[:8]:
            report = evidence / f"job-{job_id}-report.log"
            if clud:
                with report.open("xb") as stream:
                    try:
                        result = subprocess.run(
                            [
                                clud,
                                "tool",
                                "run",
                                "github/ci_failure_report.py",
                                "--",
                                "--repo",
                                repo,
                                "--run",
                                str(run_id),
                                "--job",
                                str(job_id),
                            ],
                            stdout=stream,
                            stderr=subprocess.STDOUT,
                            timeout=120,
                            check=False,
                        )
                    except subprocess.TimeoutExpired:
                        log(f"  job {job_id}: bounded tool timed out; trying fallback")
                        result = None
                    except OSError:
                        result = None
                if result is not None and result.returncode == 0 and report.stat().st_size > 0:
                    log_failure_excerpt(report, f"job {job_id} bounded report")
                    continue
                log(f"  job {job_id}: bounded tool unavailable; report: {report}")
            raw_log = evidence / f"job-{job_id}.log"
            error_log = evidence / f"job-{job_id}-error.log"
            with raw_log.open("xb") as out, error_log.open("xb") as err:
                try:
                    result = subprocess.run(
                        ["gh", "api", f"repos/{repo}/actions/jobs/{job_id}/logs"],
                        stdout=out,
                        stderr=err,
                        timeout=120,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    log(
                        f"  job {job_id}: log retrieval timed out; evidence: {raw_log}, {error_log}"
                    )
                    continue
                except OSError:
                    result = None
            if result is None or result.returncode != 0 or raw_log.stat().st_size == 0:
                log(f"  job {job_id}: log unavailable; evidence: {raw_log}, {error_log}")
                continue
            log_raw_failure_summary(raw_log, f"job {job_id} raw log")
    except (TimeoutError, subprocess.TimeoutExpired):
        log(f"  {workflow_file}: job listing timed out for run {run_id}; evidence: {evidence}")
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        log(
            f"  {workflow_file}: failure diagnostics unavailable for run {run_id}; "
            f"evidence: {evidence}"
        )


def download_verified_artifact(
    repo: str, run_id: int, name: str, state: dict[str, Any], destination: Path
) -> None:
    """Download one immutable Actions artifact ID and verify its archive before extraction."""
    response = json.loads(
        run_capture(
            ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/artifacts?name={name}&per_page=30"]
        )
    )
    entries = response.get("artifacts")
    if response.get("total_count") != 1 or not isinstance(entries, list) or len(entries) != 1:
        raise SystemExit(f"expected exactly one Actions artifact named {name} for run {run_id}")
    artifact = entries[0]
    workflow = artifact.get("workflow_run", {})
    digest = artifact.get("digest")
    artifact_id = artifact.get("id")
    archive_size = artifact.get("size_in_bytes")
    repository_id = state.get("repository", {}).get("id")
    if (
        artifact.get("name") != name
        or artifact.get("expired") is not False
        or type(artifact_id) is not int
        or artifact_id <= 0
        or type(archive_size) is not int
        or not 0 < archive_size <= 8 * 1024**3
        or not isinstance(digest, str)
        or not digest.startswith("sha256:")
        or len(digest) != 71
        or any(c not in "0123456789abcdef" for c in digest[7:])
        or type(repository_id) is not int
        or repository_id <= 0
        or workflow.get("id") != run_id
        or workflow.get("head_sha") != state.get("head_sha")
        or workflow.get("head_branch") != state.get("head_branch")
        or workflow.get("repository_id") != repository_id
        or workflow.get("head_repository_id") != repository_id
    ):
        raise SystemExit(f"Actions artifact metadata failed provenance or digest checks: {name}")
    archive = destination.parent / "artifact.zip"
    with archive.open("xb") as stream:
        run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact_id}/zip"], stdout=stream)
    if archive.stat().st_size > 8 * 1024**3:
        raise SystemExit(f"Actions artifact archive exceeds size limit: {name}")
    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest[7:]:
        raise SystemExit(f"Actions artifact archive digest mismatch: {name}")
    destination.mkdir()
    with zipfile.ZipFile(archive) as downloaded:
        members = downloaded.infolist()
        if len(members) > 10_000 or sum(member.file_size for member in members) > 8 * 1024**3:
            raise SystemExit(f"Actions artifact exceeds extraction limits: {name}")
        seen: set[str] = set()
        root = destination.resolve()
        for member in members:
            raw = member.filename
            path = PurePosixPath(raw)
            target = destination.joinpath(*path.parts)
            if (
                not raw
                or "\\" in raw
                or ":" in raw
                or path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or raw in seen
                or (member.external_attr >> 16) & 0o170000 == 0o120000
                or not target.resolve().is_relative_to(root)
            ):
                raise SystemExit(f"unsafe or duplicate entry in Actions artifact: {name}")
            seen.add(raw)
        for member in members:
            target = destination.joinpath(*PurePosixPath(member.filename).parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with downloaded.open(member) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)


def download_artifacts(
    repo: str, runs: dict[str, int], states: dict[str, dict[str, Any]]
) -> list[Path]:
    """Collect a run-owned artifact set without modifying previous evidence."""
    attempt = evidence_directory("running-process-release-")
    log(f"Release artifact evidence: {attempt}")
    built: list[Path] = []
    names: set[str] = set()

    for workflow_file, run_id in runs.items():
        artifact_name = WORKFLOWS[workflow_file]
        workflow_temp = attempt / workflow_file.removesuffix(".yml")
        workflow_temp.mkdir()
        artifact_dir = workflow_temp / artifact_name
        download_verified_artifact(repo, run_id, artifact_name, states[workflow_file], artifact_dir)
        wheel_found = False
        for path in artifact_dir.rglob("*"):
            if path.is_symlink():
                raise SystemExit(f"release artifact contains a symlink: {path}")
            if not path.is_file() or not (path.suffix == ".whl" or path.name.endswith(".tar.gz")):
                continue
            if path.name in names:
                raise SystemExit(f"duplicate release artifact filename: {path.name}")
            names.add(path.name)
            wheel_found |= path.suffix == ".whl"
            built.append(path)
        if not wheel_found:
            raise SystemExit(f"{workflow_file} did not produce a wheel")

    if set(runs) != set(WORKFLOWS):
        raise SystemExit("release artifact collection did not include every workflow")
    sdists = [path for path in built if path.name.endswith(".tar.gz")]
    if len(sdists) != 1:
        raise SystemExit(f"expected exactly one sdist, found {len(sdists)}")
    return sorted(built)


def expected_artifact_globs(name: str, version: str) -> list[str]:
    return [pattern.format(name=name, version=version) for pattern in EXPECTED_ARTIFACT_GLOBS]


def select_expected_artifacts(
    artifacts: list[Path], *, name: str, version: str
) -> tuple[list[Path], list[str]]:
    matched: list[Path] = []
    missing: list[str] = []
    by_name = {path.name: path for path in artifacts if path.exists()}
    for pattern in expected_artifact_globs(name, version):
        names = sorted(filename for filename in by_name if fnmatch.fnmatch(filename, pattern))
        if not names:
            missing.append(pattern)
            continue
        matched.append(by_name[names[0]])
    return matched, missing


def filter_missing_artifacts(artifacts: list[Path], existing_files: dict[str, str]) -> list[Path]:
    by_name = {path.name: path for path in artifacts}
    for filename, expected_digest in existing_files.items():
        path = by_name.get(filename)
        if path is None:
            raise SystemExit(f"existing PyPI artifact has no local counterpart: {filename}")
        with path.open("rb") as stream:
            actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual_digest != expected_digest:
            raise SystemExit(f"existing PyPI artifact digest mismatch: {filename}")
    missing = [path for path in artifacts if path.name not in existing_files]
    if missing:
        log("Artifacts missing from PyPI:")
        for path in missing:
            log(f"  {path.name}")
    else:
        log("All artifacts for this version are already present on PyPI")
    return missing


def preflight_unpublished_crates(source: Path, version: str) -> None:
    """Fail before any upload if a crate version already exists or cannot be checked."""
    with (source / "Cargo.toml").open("rb") as stream:
        workspace_version = (
            tomllib.load(stream).get("workspace", {}).get("package", {}).get("version")
        )
    for crate in PUBLISHABLE_CRATES:
        with (source / "crates" / crate / "Cargo.toml").open("rb") as stream:
            package = tomllib.load(stream)["package"]
        crate_version = package.get("version")
        if crate_version == {"workspace": True}:
            crate_version = workspace_version
        if package.get("name") != crate or crate_version != version:
            raise SystemExit(f"crate manifest identity/version mismatch: {crate}")
        url = (
            "https://crates.io/api/v1/crates/"
            f"{urllib.parse.quote(crate, safe='')}/{urllib.parse.quote(version, safe='')}"
        )
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "running-process-release (https://github.com/zackees/running-process)"
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            raise
        raise SystemExit(f"crate version already exists and cannot be verified: {crate} {version}")


def publish_crates(*, dry_run: bool, source: Path, sha: str) -> None:
    """Publish Rust crates to crates.io in dependency order."""
    for crate in PUBLISHABLE_CRATES:
        check_release_source(source, sha)
        log(f"Publishing {crate} to crates.io")
        cmd = _cargo_command("publish", "-p", crate, "--no-verify")
        if dry_run:
            cmd.append("--dry-run")
        result = subprocess.run(cmd, cwd=source, capture_output=True, text=True, errors="replace")
        log(f"  $ {' '.join(cmd)}")
        if result.returncode != 0:
            # An existing version is not proof that crates.io holds this source.
            # Until its checksum is verified against our package, fail closed.
            log(result.stderr)
            raise subprocess.CalledProcessError(result.returncode, cmd)
        log(result.stderr.rstrip())
        if not dry_run and crate != PUBLISHABLE_CRATES[-1]:
            log("  Waiting for crates.io to index...")
            time.sleep(30)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish running-process from remote GitHub builds"
    )
    parser.add_argument("--dry-run", action="store_true", help="build remotely but do not upload")
    parser.add_argument(
        "--skip-rust",
        action="store_true",
        help="Skip publishing Rust crates to crates.io",
    )
    args = parser.parse_args()

    try:
        run_capture(["gh", "--version"])
    except FileNotFoundError as exc:
        raise SystemExit("gh CLI is required for remote publish flow") from exc

    branch, release_sha = ensure_clean_and_pushed()
    source = prepare_release_source(release_sha)
    name, version = read_project_meta(source)
    existing_files: dict[str, str] = {}
    if not args.dry_run:
        existing_files = existing_pypi_files(name, version) or {}
        if existing_files:
            log(
                f"{name} {version} already has {len(existing_files)} PyPI file(s); "
                "verifying their digests"
            )

    repo = detect_repo()
    log(f"Publishing {name} {version} via remote GitHub builds")
    runs = {workflow_file: trigger(repo, workflow_file, branch) for workflow_file in WORKFLOWS}
    states = {
        workflow_file: wait_for_run(repo, workflow_file, run_id, branch, release_sha)
        for workflow_file, run_id in runs.items()
    }
    artifacts = download_artifacts(repo, runs, states)
    for workflow_file, run_id in runs.items():
        state = verified_run(repo, workflow_file, run_id, branch, release_sha)
        if (
            state.get("status") != "completed"
            or state.get("conclusion") != "success"
            or state["run_attempt"] != states[workflow_file]["run_attempt"]
        ):
            raise SystemExit(
                f"workflow run changed while collecting artifacts: {workflow_file} run {run_id}"
            )
    expected_artifacts, missing_expected = select_expected_artifacts(
        artifacts, name=name, version=version
    )
    if missing_expected:
        raise SystemExit(
            "expected release artifacts missing locally: " + ", ".join(missing_expected)
        )

    if args.dry_run:
        log("Dry run artifacts:")
        for artifact in expected_artifacts:
            log(f"  {artifact.name}")
        if not args.skip_rust:
            publish_crates(dry_run=True, source=source, sha=release_sha)
        return 0

    check_release_source(source, release_sha)
    to_upload = filter_missing_artifacts(expected_artifacts, existing_files)
    if not args.skip_rust:
        preflight_unpublished_crates(source, version)
    if to_upload:
        run(["uv", "publish", *[str(path) for path in to_upload]])

    if not args.skip_rust:
        publish_crates(dry_run=False, source=source, sha=release_sha)

    return 0


if __name__ == "__main__":
    sys.exit(main())
