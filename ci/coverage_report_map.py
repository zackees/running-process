"""Map isolated coverage reports back to matching checkout sources.

Raw evidence is retained. A changed checkout fails closed instead of silently
attributing coverage to different source text.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


class CoverageMapError(RuntimeError):
    """A coverage entry could not be mapped without changing its meaning."""


def _digest_beneath(root: Path, relative: Path) -> bytes:
    """Hash a regular file without following any symlink along its path."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in relative.parts[:-1]:
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise CoverageMapError(f"coverage source is not a regular file: {relative}")
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(source.fileno())

    def identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    if identity(before) != identity(after):
        raise CoverageMapError(f"coverage source changed while reading: {relative}")
    return digest.digest()


def _source_relative(path: Path, snapshot: Path) -> tuple[Path, Path] | None:
    # abspath normalizes traversal without resolving symlinks. Paths that
    # start inside the snapshot must remain there and exist as regular files.
    absolute = Path(os.path.abspath(path))
    try:
        relative = absolute.relative_to(snapshot)
    except ValueError:
        return None
    try:
        resolved = absolute.resolve(strict=True)
    except OSError as exc:
        raise CoverageMapError(f"snapshot coverage source is missing: {relative}") from exc
    if not resolved.is_relative_to(snapshot):
        raise CoverageMapError(f"snapshot coverage source escapes its tree: {relative}")
    parts = relative.parts
    if parts and parts[0] == ".venv":
        try:
            index = parts.index("site-packages")
        except ValueError:
            return None
        package = parts[index + 1 :]
        if not package or package[0] not in {"running_process", "running_process_service"}:
            return None
        return relative, Path("src", *package)
    if parts and parts[0] in {"target", "dist"}:
        return None
    return relative, relative


def _mapped_path(path: Path, snapshot: Path, checkout: Path) -> Path | None:
    relatives = _source_relative(path, snapshot)
    if relatives is None:
        absolute = Path(os.path.abspath(path))
        try:
            resolved = absolute.resolve(strict=True)
        except OSError:
            resolved = absolute
        if absolute.is_relative_to(checkout) or resolved.is_relative_to(checkout):
            raise CoverageMapError(f"coverage source bypasses snapshot: {absolute}")
        return None
    snapshot_relative, checkout_relative = relatives
    try:
        snapshot_digest = _digest_beneath(snapshot, snapshot_relative)
        checkout_digest = _digest_beneath(checkout, checkout_relative)
    except OSError as exc:
        raise CoverageMapError(
            f"cannot safely verify coverage source {checkout_relative}: {exc}"
        ) from exc
    if snapshot_digest != checkout_digest:
        raise CoverageMapError(f"source changed since coverage snapshot: {checkout_relative}")
    return checkout / checkout_relative


def _remap_lcov(raw: Path, snapshot: Path, checkout: Path) -> str:
    lines: list[str] = []
    for line in raw.read_text(encoding="utf-8").splitlines(keepends=True):
        if not line.startswith("SF:"):
            lines.append(line)
            continue
        value = line[3:].rstrip("\r\n")
        ending = line[3 + len(value) :]
        path = Path(value)
        if not path.is_absolute():
            path = snapshot / path
        mapped = _mapped_path(path, snapshot, checkout)
        lines.append(f"SF:{mapped if mapped is not None else value}{ending}")
    return "".join(lines)


def _resolve_xml_source(filename: str, sources: list[Path], snapshot: Path) -> Path:
    name = Path(filename)
    candidates = [name] if name.is_absolute() else [source / name for source in sources]
    if not candidates:
        candidates = [snapshot / name]
    existing = {Path(os.path.abspath(path)) for path in candidates if path.is_file()}
    if len(existing) != 1:
        raise CoverageMapError(f"cannot uniquely resolve Python coverage source: {filename}")
    return existing.pop()


def _remap_python_xml(raw: Path, snapshot: Path, checkout: Path) -> bytes:
    try:
        tree = ET.parse(raw)
    except (ET.ParseError, OSError) as exc:
        raise CoverageMapError(f"cannot read Python coverage XML: {exc}") from exc
    root = tree.getroot()
    sources_element = root.find("sources")
    if sources_element is None:
        raise CoverageMapError("Python coverage XML has no sources element")
    sources: list[Path] = []
    for entry in sources_element.findall("source"):
        source = Path(entry.text or ".")
        sources.append(source if source.is_absolute() else snapshot / source)
    for entry in root.findall(".//class"):
        filename = entry.get("filename")
        if not filename:
            raise CoverageMapError("Python coverage class has no filename")
        path = _resolve_xml_source(filename, sources, snapshot)
        mapped = _mapped_path(path, snapshot, checkout)
        # Unmapped entries remain absolute so changing <sources> cannot
        # accidentally point a generated/external file at checkout content.
        entry.set("filename", str(mapped.relative_to(checkout) if mapped else path))
    for entry in list(sources_element):
        sources_element.remove(entry)
    ET.SubElement(sources_element, "source").text = str(checkout)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def map_coverage_reports(
    snapshot: Path, checkout: Path, rust_report: Path, python_report: Path, output_dir: Path
) -> tuple[Path, Path]:
    """Write new mapped reports outside both source trees, preserving raw files."""
    if sys.platform != "linux":
        raise CoverageMapError("safe coverage mapping is unsupported on this host")
    snapshot = snapshot.resolve(strict=True)
    checkout = checkout.resolve(strict=True)
    output_dir = output_dir.resolve(strict=True)
    if any(output_dir == root or output_dir.is_relative_to(root) for root in (snapshot, checkout)):
        raise CoverageMapError("mapped report directory must be outside source trees")
    rust_data = _remap_lcov(rust_report, snapshot, checkout)
    python_data = _remap_python_xml(python_report, snapshot, checkout)
    rust_out = output_dir / "coverage-rust-mapped.lcov"
    python_out = output_dir / "coverage-python-mapped.xml"
    with rust_out.open("x", encoding="utf-8", newline="") as stream:
        stream.write(rust_data)
    with python_out.open("xb") as stream:
        stream.write(python_data)
    return rust_out, python_out
