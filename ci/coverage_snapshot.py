"""Create a private, non-destructive source snapshot for coverage runs.

This helper only stages inputs; the coverage runner must still isolate its
interpreter, build outputs, reports and cleanup before using it.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

# These are generated trees or repository metadata, not source inputs. Other
# ignored and untracked files are retained rather than guessed away.
EXCLUDED_ROOTS = frozenset({".git", ".venv", "target", "dist"})


class SnapshotError(RuntimeError):
    """A source tree could not be represented safely in the snapshot."""


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _inventory(root_fd: int) -> dict[Path, tuple[int, int, int, int, int, int]]:
    entries: dict[Path, tuple[int, int, int, int, int, int]] = {}

    def visit(directory_fd: int, relative: Path) -> None:
        with os.scandir(directory_fd) as scan:
            children = sorted(scan, key=lambda entry: entry.name)
        for entry in children:
            if relative == Path() and entry.name in EXCLUDED_ROOTS:
                continue
            item = relative / entry.name
            info = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise SnapshotError(f"source symlink requires explicit handling: {item}")
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise SnapshotError(f"unsupported source entry: {item}")
            identity = _identity(info)
            entries[item] = identity
            if stat.S_ISDIR(info.st_mode):
                child_fd = os.open(entry.name, _directory_flags(), dir_fd=directory_fd)
                try:
                    if _identity(os.fstat(child_fd)) != identity:
                        raise SnapshotError(f"source directory changed: {item}")
                    visit(child_fd, item)
                finally:
                    os.close(child_fd)

    scan_fd = os.open(".", _directory_flags(), dir_fd=root_fd)
    try:
        visit(scan_fd, Path())
    finally:
        os.close(scan_fd)
    return entries


def _open_source_file(
    root_fd: int,
    relative: Path,
    inventory: dict[Path, tuple[int, int, int, int, int, int]],
) -> int:
    directory_fd = os.dup(root_fd)
    parent = Path()
    try:
        for component in relative.parts[:-1]:
            parent /= component
            child_fd = os.open(component, _directory_flags(), dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
            if _identity(os.fstat(directory_fd)) != inventory[parent]:
                raise SnapshotError(f"source directory changed: {parent}")
        return os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
        )
    finally:
        os.close(directory_fd)


def _validate_evidence_parent(parent: Path) -> None:
    """Reject paths other local users could replace or inspect."""
    uid = os.geteuid()
    info = parent.stat()
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) & 0o077:
        raise SnapshotError("evidence parent must be owned by this user and private")
    for ancestor in parent.parents:
        info = ancestor.stat()
        if info.st_uid not in {0, uid}:
            raise SnapshotError(f"untrusted evidence ancestor: {ancestor}")
        writable = info.st_mode & 0o022
        trusted_sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
        if writable and not trusted_sticky:
            raise SnapshotError(f"writable evidence ancestor: {ancestor}")


def snapshot_source(source: Path, evidence_parent: Path) -> Path:
    """Copy actual working-tree inputs to a unique retained private directory.

    The evidence parent must already exist outside the source tree. Symlinks,
    submodules and concurrent input changes fail closed, leaving the partial
    snapshot available for diagnosis rather than modifying the original tree.
    """
    if sys.platform != "linux":
        raise SnapshotError("private coverage snapshots are unsupported on this host")
    source = source.resolve(strict=True)
    evidence_parent = evidence_parent.resolve(strict=True)
    if not source.is_dir() or not evidence_parent.is_dir():
        raise SnapshotError("source and evidence parent must be directories")
    if evidence_parent == source or evidence_parent.is_relative_to(source):
        raise SnapshotError("coverage evidence must be outside the source tree")
    _validate_evidence_parent(evidence_parent)
    if (source / ".gitmodules").exists():
        raise SnapshotError("coverage snapshot does not yet support submodules")
    run_dir = Path(tempfile.mkdtemp(prefix="coverage-", dir=evidence_parent))
    snapshot = run_dir / "source"
    snapshot.mkdir(mode=0o700)
    try:
        root_fd = os.open(source, _directory_flags())
        root_identity = _identity(os.fstat(root_fd))
        try:
            before = _inventory(root_fd)
            _copy_snapshot(root_fd, before, snapshot)
            if _inventory(root_fd) != before:
                raise SnapshotError("source changed during snapshot")
            if _identity(os.stat(source, follow_symlinks=False)) != root_identity:
                raise SnapshotError("source root changed during snapshot")
        finally:
            os.close(root_fd)
    except (OSError, SnapshotError) as exc:
        raise SnapshotError(f"{exc}; partial evidence retained at {run_dir}") from exc
    return snapshot


def _copy_snapshot(
    root_fd: int,
    inventory: dict[Path, tuple[int, int, int, int, int, int]],
    snapshot: Path,
) -> None:
    for relative, identity in inventory.items():
        dst = snapshot / relative
        if stat.S_ISDIR(identity[2]):
            dst.mkdir(mode=0o700)
            continue
        fd = _open_source_file(root_fd, relative, inventory)
        with os.fdopen(fd, "rb") as incoming, dst.open("xb") as outgoing:
            if _identity(os.fstat(incoming.fileno())) != identity:
                raise SnapshotError(f"source changed while opening: {relative}")
            shutil.copyfileobj(incoming, outgoing)
            if _identity(os.fstat(incoming.fileno())) != identity:
                raise SnapshotError(f"source changed while copying: {relative}")
        # Preserve executable bits for scripts, without sharing file ownership.
        dst.chmod(stat.S_IMODE(identity[2]))
