from __future__ import annotations

import importlib
import subprocess
from pathlib import Path

import pytest


def _load_publish_module():
    return importlib.import_module("ci.publish")


def test_run_capture_uses_replacement_decoding(monkeypatch) -> None:
    module = _load_publish_module()
    calls: list[dict[str, object]] = []

    def fake_run(cmd, check=True, **kwargs):
        calls.append({"cmd": cmd, "check": check, **kwargs})
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="bad\ufffdtext\n",
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    result = module.run_capture(["gh", "run", "view"])

    assert result == "bad\ufffdtext"
    assert calls == [
        {
            "cmd": ["gh", "run", "view"],
            "check": True,
            "capture_output": True,
            "text": True,
            "errors": "replace",
        }
    ]


def test_run_capture_allow_failure_uses_replacement_decoding(monkeypatch) -> None:
    module = _load_publish_module()
    calls: list[dict[str, object]] = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="bad\ufffdtext\n",
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    result = module.run_capture_allow_failure(["gh", "run", "view"])

    assert result.returncode == 1
    assert result.stdout == "bad\ufffdtext\n"
    assert calls == [
        {
            "cmd": ["gh", "run", "view"],
            "capture_output": True,
            "text": True,
            "errors": "replace",
        }
    ]


def test_release_evidence_directory_must_be_outside_checkout(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    with pytest.raises(SystemExit, match="outside the checkout"):
        module.evidence_directory("release-")
    assert not list(tmp_path.iterdir())


def test_failure_logs_do_not_overwrite_existing_dist(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "keep.log").write_text("prior", encoding="utf-8")
    monkeypatch.setattr(module, "DIST_DIR", dist)
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)

    def fake_run(cmd, **kwargs):
        kwargs["stdout"].write(b"failure")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    module.display_failure_logs("owner/repo", 1, "test.yml")
    assert (dist / "keep.log").read_text(encoding="utf-8") == "prior"
    assert len(list(tmp_path.glob("running-process-release-logs-*/job-44.log"))) == 2


def test_failed_jobs_use_small_complete_pages(monkeypatch) -> None:
    import json

    module = _load_publish_module()
    calls = []

    def get(cmd, **_kwargs):
        endpoint = cmd[2]
        calls.append(endpoint)
        page = int(endpoint.rsplit("page=", 1)[1])
        start = (page - 1) * 30
        jobs = [
            {
                "id": index + 1,
                "status": "completed",
                "conclusion": "failure" if index == 64 else "success",
            }
            for index in range(start, min(start + 30, 65))
        ]
        return json.dumps({"total_count": 65, "jobs": jobs})

    monkeypatch.setattr(module, "run_capture", get)
    assert module.failed_job_ids("owner/repo", 1) == [65]
    assert len(calls) == 3
    assert all("per_page=30" in call for call in calls)


def test_failed_job_listing_rejects_incomplete_pages(monkeypatch) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(
        module, "run_capture", lambda _cmd, **_kwargs: '{"total_count":2,"jobs":[]}'
    )
    with pytest.raises(ValueError, match="incomplete"):
        module.failed_job_ids("owner/repo", 1)


def test_failed_job_listing_has_an_overall_deadline(monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    module = _load_publish_module()
    ticks = iter([0.0, 0.0, 121.0])
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    jobs = [{"id": i, "status": "completed", "conclusion": "success"} for i in range(1, 31)]
    monkeypatch.setattr(
        module, "run_capture", lambda _cmd, **_kwargs: json.dumps({"total_count": 31, "jobs": jobs})
    )
    with pytest.raises(TimeoutError, match="observation deadline"):
        module.failed_job_ids("owner/repo", 1)


def test_failed_job_listing_rejects_nonterminal_job(monkeypatch) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(
        module,
        "run_capture",
        lambda _cmd, **_kwargs: (
            '{"total_count":1,"jobs":[{"id":1,"status":"in_progress","conclusion":null}]}'
        ),
    )
    with pytest.raises(ValueError, match="nonterminal"):
        module.failed_job_ids("owner/repo", 1)


def test_failure_report_prefers_blessed_tool(monkeypatch, tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: "/bin/clud")
    monkeypatch.setattr(module.sys, "platform", "linux")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        kwargs["stdout"].write(b"bounded failure report")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    assert calls[0][:4] == ["/bin/clud", "tool", "run", "github/ci_failure_report.py"]
    assert "--job" in calls[0]
    assert "44" in calls[0]
    assert "bounded failure report" in capsys.readouterr().err


def test_blessed_report_keeps_primary_error_and_continuation(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: "/bin/clud")
    monkeypatch.setattr(module.sys, "platform", "linux")

    def fake_run(cmd, **kwargs):
        kwargs["stdout"].write(b"primary error\n" + b"x" * 5000 + b"\nFull raw log: /evidence\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    output = capsys.readouterr().err
    assert "primary error" in output
    assert "Full raw log: /evidence" in output
    assert "excerpt truncated" in output
    assert len(output.encode()) < 1400


def test_invalid_utf8_in_report_does_not_hide_continuation(tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    path = tmp_path / "report.log"
    path.write_bytes(b"primary error\n" + b"\xff" * 3000 + b"\nFull raw log: /evidence\n")
    module.log_failure_excerpt(path, "job 44")
    output = capsys.readouterr().err
    assert "primary error" in output
    assert "Full raw log: /evidence" in output
    assert len(output.encode()) < 1400


def test_job_listing_timeout_reports_unavailable_without_hiding_failure(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)

    def timed_out(command, *, timeout):
        assert 0 < timeout <= 30
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(module, "run_capture", timed_out)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    assert "job listing timed out" in capsys.readouterr().err
    assert len(list(tmp_path.glob("running-process-release-logs-*"))) == 1


def test_failure_fallback_bounds_output_and_keeps_full_log(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)
    payload = ("failure " + "é" * 100_000).encode()

    def fake_run(cmd, **kwargs):
        kwargs["stdout"].write(payload)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    output = capsys.readouterr().err
    assert len(output.encode()) < 1400
    assert "possible failure signals" in output
    assert "failure" in output
    assert next(tmp_path.glob("running-process-release-logs-*/job-44.log")).read_bytes() == payload


def test_job_log_timeout_keeps_partial_evidence(monkeypatch, tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)

    def timeout(command, **kwargs):
        kwargs["stdout"].write(b"partial log")
        raise subprocess.TimeoutExpired(command, 120)

    monkeypatch.setattr(module.subprocess, "run", timeout)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    assert "log retrieval timed out" in capsys.readouterr().err
    assert (
        next(tmp_path.glob("running-process-release-logs-*/job-44.log")).read_bytes()
        == b"partial log"
    )


def test_fallback_finds_error_in_middle_of_noisy_log(monkeypatch, tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "failed_job_ids", lambda *_args: [44])
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)
    payload = (
        b"routine success\n" * 3000
        + b"error: unique compiler failure\n"
        + b"routine success\n" * 3000
    )

    def fake_run(cmd, **kwargs):
        kwargs["stdout"].write(payload)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.display_failure_logs("owner/repo", 1, "test.yml")
    output = capsys.readouterr().err
    assert "unique compiler failure" in output
    assert len(output.encode()) < 1400
    assert next(tmp_path.glob("running-process-release-logs-*/job-44.log")).read_bytes() == payload


def test_fallback_marks_unrecognized_output_and_retains_it(tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    path = tmp_path / "job.log"
    path.write_bytes(b"routine output without diagnostic markers\n")
    module.log_raw_failure_summary(path, "job 44")
    output = capsys.readouterr().err
    assert "no recognized failure signals" in output
    assert "routine output" in output
    assert path.read_bytes() == b"routine output without diagnostic markers\n"


def test_fallback_marks_incomplete_scan_after_a_signal(monkeypatch, tmp_path: Path, capsys) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "RAW_FAILURE_SCAN_LIMIT", 32)
    path = tmp_path / "job.log"
    path.write_bytes(b"error first\n" + b"ordinary line\n" * 30)
    module.log_raw_failure_summary(path, "job 44")
    output = capsys.readouterr().err
    assert "error first" in output
    assert "scan incomplete" in output


def test_fallback_marks_scan_limit_and_keeps_unscanned_evidence(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "RAW_FAILURE_SCAN_LIMIT", 32)
    path = tmp_path / "job.log"
    payload = b"ordinary line\n" * 30 + b"error beyond scan limit\n"
    path.write_bytes(payload)
    module.log_raw_failure_summary(path, "job 44")
    output = capsys.readouterr().err
    assert "scan limited" in output
    assert path.read_bytes() == payload


def test_download_artifacts_preserves_previous_and_separates_attempts(
    monkeypatch, tmp_path: Path
) -> None:
    module = _load_publish_module()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "existing").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(module, "DIST_DIR", dist)
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    calls = []

    def download(_repo, run_id, name, _state, destination):
        calls.append((run_id, name))
        destination.mkdir()
        (destination / f"{name}.whl").write_text("wheel", encoding="utf-8")
        if name == "wheels-linux-x86":
            (destination / "source.tar.gz").write_text("source", encoding="utf-8")

    monkeypatch.setattr(module, "download_verified_artifact", download)
    runs = {name: i for i, name in enumerate(module.WORKFLOWS, start=1)}
    states = {name: {} for name in runs}
    first = module.download_artifacts("owner/repo", runs, states)
    second = module.download_artifacts("owner/repo", runs, states)
    assert len(calls) == 2 * len(runs)
    assert set(first).isdisjoint(second)
    assert all(path.is_file() for path in first + second)
    assert (dist / "existing").read_text(encoding="utf-8") == "keep"


def test_download_failure_retains_prior_and_partial_evidence(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "prior.whl").write_text("prior", encoding="utf-8")
    monkeypatch.setattr(module, "DIST_DIR", dist)
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)

    def failed_download(_repo, _id, _name, _state, destination):
        (destination.parent / "partial").write_text("evidence", encoding="utf-8")
        raise RuntimeError("download failed")

    monkeypatch.setattr(module, "download_verified_artifact", failed_download)
    with pytest.raises(RuntimeError, match="download failed"):
        module.download_artifacts(
            "owner/repo", {"linux-x86-build.yml": 1}, {"linux-x86-build.yml": {}}
        )
    assert (dist / "prior.whl").read_text(encoding="utf-8") == "prior"
    assert len(list(tmp_path.glob("running-process-release-*/linux-x86-build/partial"))) == 1


def test_duplicate_downloaded_filenames_are_rejected(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "DIST_DIR", tmp_path / "dist")
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)

    def download(_repo, _id, _name, _state, destination):
        destination.mkdir()
        (destination / "same.whl").write_text("wheel", encoding="utf-8")

    monkeypatch.setattr(module, "download_verified_artifact", download)
    runs = {"linux-x86-build.yml": 1, "linux-arm-build.yml": 2}
    with pytest.raises(SystemExit, match="duplicate release artifact filename"):
        module.download_artifacts("owner/repo", runs, {name: {} for name in runs})
    assert len(list(tmp_path.glob("running-process-release-*/**/same.whl"))) == 2


def test_artifact_archive_digest_and_entries_are_verified(monkeypatch, tmp_path: Path) -> None:
    import hashlib
    import io
    import json
    import zipfile

    module = _load_publish_module()
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as archive:
        archive.writestr("file.whl", b"wheel")
    payload = blob.getvalue()
    metadata = {
        "total_count": 1,
        "artifacts": [
            {
                "id": 9,
                "name": "wheels",
                "expired": False,
                "size_in_bytes": len(payload),
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                "workflow_run": {
                    "id": 123,
                    "head_sha": "abc",
                    "head_branch": "main",
                    "repository_id": 42,
                    "head_repository_id": 42,
                },
            }
        ],
    }
    state = {"head_sha": "abc", "head_branch": "main", "repository": {"id": 42}}
    monkeypatch.setattr(module, "run_capture", lambda _cmd: json.dumps(metadata))
    monkeypatch.setattr(module, "run", lambda _cmd, stdout: stdout.write(payload))
    destination = tmp_path / "good" / "wheels"
    destination.parent.mkdir()
    module.download_verified_artifact("owner/repo", 123, "wheels", state, destination)
    assert (destination / "file.whl").read_bytes() == b"wheel"

    metadata["artifacts"][0]["digest"] = "sha256:" + "0" * 64
    destination = tmp_path / "bad" / "wheels"
    destination.parent.mkdir()
    with pytest.raises(SystemExit, match="digest mismatch"):
        module.download_verified_artifact("owner/repo", 123, "wheels", state, destination)
    assert (destination.parent / "artifact.zip").read_bytes() == payload
    assert not destination.exists()


@pytest.mark.parametrize(
    "unsafe_name", ["../escape", "/absolute", "C:/escape", "\\\\server\\share\\escape"]
)
def test_artifact_archive_rejects_unsafe_paths(
    monkeypatch, tmp_path: Path, unsafe_name: str
) -> None:
    import hashlib
    import io
    import json
    import zipfile

    module = _load_publish_module()
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as archive:
        archive.writestr(unsafe_name, b"unsafe")
    payload = blob.getvalue()
    metadata = {
        "total_count": 1,
        "artifacts": [
            {
                "id": 9,
                "name": "wheels",
                "expired": False,
                "size_in_bytes": len(payload),
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                "workflow_run": {
                    "id": 123,
                    "head_sha": "abc",
                    "head_branch": "main",
                    "repository_id": 42,
                    "head_repository_id": 42,
                },
            }
        ],
    }
    state = {"head_sha": "abc", "head_branch": "main", "repository": {"id": 42}}
    monkeypatch.setattr(module, "run_capture", lambda _cmd: json.dumps(metadata))
    monkeypatch.setattr(module, "run", lambda _cmd, stdout: stdout.write(payload))
    with pytest.raises(SystemExit, match="unsafe or duplicate"):
        module.download_verified_artifact("owner/repo", 123, "wheels", state, tmp_path / "wheels")
    assert not (tmp_path.parent / "escape").exists()


def test_select_expected_artifacts_returns_only_matching_existing_files(tmp_path: Path) -> None:
    module = _load_publish_module()
    artifacts = [
        tmp_path / "running_process-3.0.3.tar.gz",
        tmp_path / "running_process-3.0.3-cp313-cp313-win_amd64.whl",
        tmp_path / "running_process-3.0.3-cp313-cp313-win_arm64.whl",
        tmp_path / "running_process-3.0.3-cp313-cp313-macosx_11_0_arm64.whl",
        tmp_path / "running_process-3.0.3-cp313-cp313-musllinux_1_2_aarch64.whl",
        tmp_path / "stray-file.whl",
    ]
    for path in artifacts:
        path.write_text("artifact", encoding="utf-8")

    selected, missing = module.select_expected_artifacts(
        artifacts, name="running_process", version="3.0.3"
    )

    assert {path.name for path in selected} == {
        "running_process-3.0.3.tar.gz",
        "running_process-3.0.3-cp313-cp313-win_amd64.whl",
        "running_process-3.0.3-cp313-cp313-win_arm64.whl",
        "running_process-3.0.3-cp313-cp313-macosx_11_0_arm64.whl",
        "running_process-3.0.3-cp313-cp313-musllinux_1_2_aarch64.whl",
    }
    assert missing == [
        "running_process-3.0.3-*linux*_x86_64.whl",
        "running_process-3.0.3-*-macosx*_x86_64.whl",
    ]


def test_select_expected_artifacts_skips_missing_files_on_disk(tmp_path: Path) -> None:
    module = _load_publish_module()
    present = tmp_path / "running_process-3.0.3.tar.gz"
    missing_file = tmp_path / "running_process-3.0.3-cp313-cp313-win_amd64.whl"
    present.write_text("artifact", encoding="utf-8")

    selected, missing = module.select_expected_artifacts(
        [present, missing_file], name="running_process", version="3.0.3"
    )

    assert [path.name for path in selected] == ["running_process-3.0.3.tar.gz"]
    assert "running_process-3.0.3-*-win_amd64.whl" in missing


def test_dispatch_uses_returned_run_id_and_fails_closed_without_one(monkeypatch) -> None:
    module = _load_publish_module()
    calls = []
    monkeypatch.setattr(
        module, "run_capture", lambda cmd: calls.append(cmd) or '{"workflow_run_id":123}'
    )
    assert module.trigger("owner/repo", "test.yml", "main") == 123
    assert "return_run_details=true" in calls[0]
    assert "inputs[build-mode]=release" in calls[0]
    monkeypatch.setattr(module, "run_capture", lambda _cmd: "")
    with pytest.raises(SystemExit, match="did not return a workflow run ID"):
        module.trigger("owner/repo", "test.yml", "main")


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "head_sha",
        "head_branch",
        "event",
        "path",
        "repository",
        "head_repository",
        "run_attempt",
    ],
)
def test_run_provenance_rejects_a_different_run(monkeypatch, field: str) -> None:
    module = _load_publish_module()
    state = {
        "id": 123,
        "head_sha": "abc",
        "head_branch": "main",
        "event": "workflow_dispatch",
        "path": ".github/workflows/test.yml@main",
        "repository": {"full_name": "owner/repo"},
        "head_repository": {"full_name": "owner/repo"},
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }
    state[field] = (
        {"full_name": "other/repo"} if field in {"repository", "head_repository"} else None
    )
    monkeypatch.setattr(module, "run_capture", lambda _cmd: __import__("json").dumps(state))
    with pytest.raises(SystemExit, match="provenance mismatch"):
        module.verified_run("owner/repo", "test.yml", 123, "main", "abc")


def test_wait_uses_compact_watcher_then_verifies_terminal_state(
    monkeypatch, tmp_path: Path
) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    states = iter(
        [
            {"status": "in_progress", "run_attempt": 1},
            {"status": "completed", "conclusion": "success", "run_attempt": 1},
        ]
    )
    monkeypatch.setattr(module, "verified_run", lambda *_a: next(states))
    calls = []

    def fake_watch(command, **kwargs):
        calls.append(command)
        kwargs["stdout"].write(b"bounded-context watcher log")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_watch)
    assert (
        module.wait_for_run("owner/repo", "test.yml", 123, "main", "abc")["status"] == "completed"
    )
    assert calls[0][:4] == ["gh", "run", "watch", "123"]
    assert "--compact" in calls[0]
    assert "--exit-status" in calls[0]
    assert len(list(tmp_path.glob("running-process-release-watch-*/watch.log"))) == 1


def test_watcher_timeout_does_not_claim_remote_failure(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(
        module, "verified_run", lambda *_a: {"status": "in_progress", "run_attempt": 1}
    )

    def timeout(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 10)

    monkeypatch.setattr(module.subprocess, "run", timeout)
    monkeypatch.setattr(
        module, "display_failure_logs", lambda *_a: pytest.fail("run is still live")
    )
    with pytest.raises(SystemExit, match="may still be active"):
        module.wait_for_run("owner/repo", "test.yml", 123, "main", "abc")


def test_watcher_failure_with_live_run_is_not_a_build_failure(monkeypatch, tmp_path: Path) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(
        module, "verified_run", lambda *_a: {"status": "in_progress", "run_attempt": 1}
    )
    monkeypatch.setattr(
        module.subprocess, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 3)
    )
    monkeypatch.setattr(
        module, "display_failure_logs", lambda *_a: pytest.fail("run is still live")
    )
    with pytest.raises(SystemExit, match=r"watcher ended.*may still be active"):
        module.wait_for_run("owner/repo", "test.yml", 123, "main", "abc")


def test_missing_platform_artifacts_block_release_before_publishing(monkeypatch) -> None:
    module = _load_publish_module()
    monkeypatch.setattr("sys.argv", ["publish", "--dry-run"])
    monkeypatch.setattr(module, "run_capture", lambda *_a, **_k: "ok")
    monkeypatch.setattr(module, "read_project_meta", lambda _source: ("running_process", "3.0.3"))
    monkeypatch.setattr(module, "ensure_clean_and_pushed", lambda: ("main", "abc"))
    monkeypatch.setattr(module, "prepare_release_source", lambda _sha: Path("/isolated/source"))
    monkeypatch.setattr(module, "detect_repo", lambda: "owner/repo")
    monkeypatch.setattr(module, "trigger", lambda *_a: 1)
    monkeypatch.setattr(module, "wait_for_run", lambda *_a: {"run_attempt": 1})
    monkeypatch.setattr(
        module,
        "verified_run",
        lambda *_a: {"status": "completed", "conclusion": "success", "run_attempt": 1},
    )
    monkeypatch.setattr(module, "download_artifacts", lambda *_a: [])
    monkeypatch.setattr(module, "publish_crates", lambda **_k: pytest.fail("must not publish"))
    with pytest.raises(SystemExit, match="expected release artifacts missing"):
        module.main()


def test_release_source_remains_at_selected_commit_after_checkout_changes(
    monkeypatch, tmp_path: Path
) -> None:
    module = _load_publish_module()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "source.txt").write_text("selected", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "source.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(module, "ROOT", repo)
    monkeypatch.setattr(module, "DIST_DIR", tmp_path / "dist")
    monkeypatch.setattr(module, "EVIDENCE_ROOT", tmp_path)
    source = module.prepare_release_source(sha)
    (repo / "source.txt").write_text("later checkout edit", encoding="utf-8")
    assert (source / "source.txt").read_text(encoding="utf-8") == "selected"
    module.check_release_source(source, sha)
    (source / "source.txt").write_text("unexpected snapshot edit", encoding="utf-8")
    with pytest.raises(SystemExit, match="isolated release source changed"):
        module.check_release_source(source, sha)


def test_changed_isolated_source_blocks_publishing(monkeypatch) -> None:
    module = _load_publish_module()
    monkeypatch.setattr(module, "run_capture", lambda cmd: "changed" if "status" in cmd else "abc")
    with pytest.raises(SystemExit, match="isolated release source changed"):
        module.check_release_source(Path("/isolated/source"), "abc")


def test_pypi_metadata_requires_a_valid_digest(monkeypatch) -> None:
    import io
    import json

    module = _load_publish_module()

    def response(digest):
        data = {"releases": {"1.0": [{"filename": "wheel.whl", "digests": {"sha256": digest}}]}}
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *_a, **_k: response("a" * 64))
    assert module.existing_pypi_files("project", "1.0") == {"wheel.whl": "a" * 64}
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *_a, **_k: response("bad"))
    with pytest.raises(SystemExit, match="valid SHA-256"):
        module.existing_pypi_files("project", "1.0")


def test_existing_pypi_artifacts_must_match_local_digests(tmp_path: Path) -> None:
    import hashlib

    module = _load_publish_module()
    existing = tmp_path / "existing.whl"
    missing = tmp_path / "new.whl"
    existing.write_bytes(b"verified wheel")
    missing.write_bytes(b"new wheel")
    digest = hashlib.sha256(existing.read_bytes()).hexdigest()
    assert module.filter_missing_artifacts([existing, missing], {"existing.whl": digest}) == [
        missing
    ]
    with pytest.raises(SystemExit, match="digest mismatch"):
        module.filter_missing_artifacts([existing, missing], {"existing.whl": "0" * 64})
    with pytest.raises(SystemExit, match="no local counterpart"):
        module.filter_missing_artifacts([missing], {"existing.whl": digest})


@pytest.mark.parametrize("existing_index", [0, 1])
def test_crates_preflight_rejects_existing_versions_before_upload(
    monkeypatch, tmp_path: Path, existing_index: int
) -> None:
    import io
    import urllib.error

    module = _load_publish_module()
    (tmp_path / "Cargo.toml").write_text(
        '[workspace.package]\nversion = "1.0.0"\n', encoding="utf-8"
    )
    for index, crate in enumerate(module.PUBLISHABLE_CRATES):
        directory = tmp_path / "crates" / crate
        directory.mkdir(parents=True)
        version = "version.workspace = true" if index else 'version = "1.0.0"'
        (directory / "Cargo.toml").write_text(
            f'[package]\nname = "{crate}"\n{version}\n', encoding="utf-8"
        )
    calls = []

    def fake_urlopen(request, **_kwargs):
        calls.append(request.full_url)
        if len(calls) - 1 == existing_index:
            return io.BytesIO(b"{}")
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SystemExit, match="crate version already exists"):
        module.preflight_unpublished_crates(tmp_path, "1.0.0")
    assert len(calls) == existing_index + 1


def test_crates_preflight_accepts_repository_inherited_version(monkeypatch) -> None:
    import urllib.error

    module = _load_publish_module()
    _, version = module.read_project_meta()

    def not_found(request, **_kwargs):
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

    monkeypatch.setattr(module.urllib.request, "urlopen", not_found)
    module.preflight_unpublished_crates(module.ROOT, version)


def test_crates_preflight_failure_blocks_all_publication(monkeypatch) -> None:
    module = _load_publish_module()
    monkeypatch.setattr("sys.argv", ["publish"])
    monkeypatch.setattr(module, "run_capture", lambda *_a, **_k: "ok")
    monkeypatch.setattr(module, "ensure_clean_and_pushed", lambda: ("main", "abc"))
    monkeypatch.setattr(module, "prepare_release_source", lambda _sha: Path("/isolated/source"))
    monkeypatch.setattr(module, "read_project_meta", lambda _source: ("running_process", "3.0.3"))
    monkeypatch.setattr(module, "existing_pypi_files", lambda *_a: {})
    monkeypatch.setattr(module, "detect_repo", lambda: "owner/repo")
    monkeypatch.setattr(module, "trigger", lambda *_a: 1)
    monkeypatch.setattr(module, "wait_for_run", lambda *_a: {"run_attempt": 1})
    monkeypatch.setattr(
        module,
        "verified_run",
        lambda *_a: {"status": "completed", "conclusion": "success", "run_attempt": 1},
    )
    monkeypatch.setattr(module, "download_artifacts", lambda *_a: [])
    monkeypatch.setattr(
        module, "select_expected_artifacts", lambda *_a, **_k: ([Path("new.whl")], [])
    )
    monkeypatch.setattr(module, "check_release_source", lambda *_a: None)
    monkeypatch.setattr(module, "filter_missing_artifacts", lambda artifacts, _existing: artifacts)
    monkeypatch.setattr(
        module,
        "preflight_unpublished_crates",
        lambda *_a: (_ for _ in ()).throw(SystemExit("crate already exists")),
    )
    monkeypatch.setattr(module, "run", lambda *_a, **_k: pytest.fail("must not upload"))
    monkeypatch.setattr(module, "publish_crates", lambda **_k: pytest.fail("must not publish"))
    with pytest.raises(SystemExit, match="crate already exists"):
        module.main()


def test_existing_crate_error_does_not_count_as_success(monkeypatch) -> None:
    module = _load_publish_module()
    calls = []
    monkeypatch.setattr(module, "check_release_source", lambda *_a: None)

    def fail(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="crate already exists")

    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        module.publish_crates(dry_run=False, source=Path("/isolated/source"), sha="abc")
    assert len(calls) == 1


def test_publishable_crates_include_py_after_running_process() -> None:
    module = _load_publish_module()

    # Wave 7 of #165: post-consolidation crate set. The split crates
    # (proto, client, daemon) all merged into `running-process`.
    assert module.PUBLISHABLE_CRATES == [
        "running-process",
        "running-process-py",
    ]


def test_publish_crates_runs_in_dependency_order(monkeypatch) -> None:
    module = _load_publish_module()
    seen: list[list[str]] = []
    sleeps: list[int] = []

    def fake_run(cmd, capture_output=True, text=True, errors="replace", cwd=None):
        del capture_output, text, errors
        assert cwd == Path("/isolated/source")
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    # A missing Soldr must not silently route publishing through bare Cargo.
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(module, "check_release_source", lambda source, sha: None)

    module.publish_crates(dry_run=False, source=Path("/isolated/source"), sha="abc")

    assert seen == [
        ["soldr", "cargo", "publish", "-p", "running-process", "--no-verify"],
        ["soldr", "cargo", "publish", "-p", "running-process-py", "--no-verify"],
    ]
    assert sleeps == [30]


def test_publish_crates_routes_through_soldr_when_available(monkeypatch) -> None:
    module = _load_publish_module()
    seen: list[list[str]] = []
    sleeps: list[int] = []

    def fake_run(cmd, capture_output=True, text=True, errors="replace", cwd=None):
        del capture_output, text, errors
        assert cwd == Path("/isolated/source")
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/usr/local/bin/soldr" if name == "soldr" else None,
    )
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(module, "check_release_source", lambda source, sha: None)

    module.publish_crates(dry_run=False, source=Path("/isolated/source"), sha="abc")

    assert seen == [
        ["soldr", "cargo", "publish", "-p", "running-process", "--no-verify"],
        ["soldr", "cargo", "publish", "-p", "running-process-py", "--no-verify"],
    ]
    assert sleeps == [30]
