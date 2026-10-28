from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ci import coverage_snapshot

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="private snapshots are Linux-only")


def test_snapshot_copies_dirty_and_untracked_files_without_touching_outputs(tmp_path: Path) -> None:
    source = tmp_path / "checkout"
    evidence = tmp_path / "evidence"
    (source / "src").mkdir(parents=True)
    evidence.mkdir(mode=0o700)
    (source / "src" / "edited.rs").write_text("uncommitted edit")
    (source / "src" / "untracked.py").write_text("untracked")
    (source / ".config").mkdir()
    (source / ".config" / "settings").write_text("ignored config")
    for name in ("target", "dist", ".venv", ".git"):
        (source / name).mkdir()
        (source / name / "keep").write_text(name)

    snapshot = coverage_snapshot.snapshot_source(source, evidence)

    assert (snapshot / "src" / "edited.rs").read_text() == "uncommitted edit"
    assert (snapshot / "src" / "untracked.py").read_text() == "untracked"
    assert (snapshot / ".config" / "settings").read_text() == "ignored config"
    (snapshot / "src" / "edited.rs").write_text("snapshot edit")
    assert (source / "src" / "edited.rs").read_text() == "uncommitted edit"
    for name in ("target", "dist", ".venv", ".git"):
        assert not (snapshot / name).exists()
        assert (source / name / "keep").read_text() == name


def test_concurrent_snapshots_have_distinct_private_directories(tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    (source / "input").write_text("source")
    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots = list(
            pool.map(lambda _: coverage_snapshot.snapshot_source(source, evidence), range(2))
        )
    assert snapshots[0] != snapshots[1]
    assert all((path / "input").read_text() == "source" for path in snapshots)
    if os.name != "nt":
        assert all(path.parent.stat().st_mode & 0o077 == 0 for path in snapshots)


def test_symlink_is_rejected_without_modifying_target(tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    target = tmp_path / "external"
    target.write_text("original")
    try:
        (source / "link").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(coverage_snapshot.SnapshotError, match="symlink.*retained"):
        coverage_snapshot.snapshot_source(source, evidence)
    assert target.read_text() == "original"
    assert len(list(evidence.iterdir())) == 1


def test_changed_input_fails_and_retains_partial_evidence(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    original = source / "file"
    original.write_text("before")
    copy = coverage_snapshot.shutil.copyfileobj

    def mutate_after_copy(incoming, outgoing):
        copy(incoming, outgoing)
        original.write_text("changed during copy")

    monkeypatch.setattr(coverage_snapshot.shutil, "copyfileobj", mutate_after_copy)
    with pytest.raises(coverage_snapshot.SnapshotError, match="source changed.*retained"):
        coverage_snapshot.snapshot_source(source, evidence)
    assert original.read_text() == "changed during copy"
    assert len(list(evidence.iterdir())) == 1


def test_snapshot_refuses_nested_evidence_and_submodules(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    nested = source / "evidence"
    nested.mkdir()
    with pytest.raises(coverage_snapshot.SnapshotError, match="outside"):
        coverage_snapshot.snapshot_source(source, nested)
    evidence = tmp_path / "evidence"
    evidence.mkdir(mode=0o700)
    (source / ".gitmodules").write_text("[submodule example]")
    with pytest.raises(coverage_snapshot.SnapshotError, match="submodules"):
        coverage_snapshot.snapshot_source(source, evidence)


def test_replaced_directory_cannot_redirect_snapshot(monkeypatch, tmp_path: Path) -> None:
    source, evidence, outside = tmp_path / "source", tmp_path / "evidence", tmp_path / "outside"
    (source / "dir").mkdir(parents=True)
    evidence.mkdir(mode=0o700)
    outside.mkdir()
    (source / "dir" / "file").write_text("source")
    (outside / "file").write_text("external secret")
    original_open = coverage_snapshot._open_source_file

    def replace_directory(root_fd, relative, inventory):
        (source / "dir").rename(source / "moved")
        (source / "dir").symlink_to(outside, target_is_directory=True)
        return original_open(root_fd, relative, inventory)

    monkeypatch.setattr(coverage_snapshot, "_open_source_file", replace_directory)
    with pytest.raises(coverage_snapshot.SnapshotError, match="retained"):
        coverage_snapshot.snapshot_source(source, evidence)
    copied = list(evidence.glob("coverage-*/source/dir/file"))
    assert not copied
    assert (outside / "file").read_text() == "external secret"


def test_windows_fails_before_creating_unprotected_snapshot(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    monkeypatch.setattr(coverage_snapshot.sys, "platform", "win32")
    with pytest.raises(coverage_snapshot.SnapshotError, match="unsupported"):
        coverage_snapshot.snapshot_source(source, evidence)
    assert list(evidence.iterdir()) == []


def test_replaced_file_fifo_does_not_block(monkeypatch, tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    original = source / "file"
    original.write_text("source")
    original_open = coverage_snapshot._open_source_file

    def replace_file(root_fd, relative, inventory):
        original.rename(source / "moved")
        os.mkfifo(original)
        return original_open(root_fd, relative, inventory)

    monkeypatch.setattr(coverage_snapshot, "_open_source_file", replace_file)
    with pytest.raises(coverage_snapshot.SnapshotError, match="changed.*retained"):
        coverage_snapshot.snapshot_source(source, evidence)
    assert (source / "moved").read_text() == "source"


def test_untrusted_evidence_parent_rejected(tmp_path: Path) -> None:
    source, evidence = tmp_path / "source", tmp_path / "evidence"
    source.mkdir()
    evidence.mkdir(mode=0o700)
    evidence.chmod(0o755)
    with pytest.raises(coverage_snapshot.SnapshotError, match="private"):
        coverage_snapshot.snapshot_source(source, evidence)
    assert list(evidence.iterdir()) == []
