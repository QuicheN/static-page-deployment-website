"""Tar helpers for moving directories in and out of sandboxes (archives are untrusted)."""

import io
import tarfile
from pathlib import Path


def tar_bytes(source: Path, arcname: str | None = None) -> bytes:
    """A gzipped tar of a file or directory. Symlinks are stored as links, never followed."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(source, arcname=arcname if arcname is not None else source.name)
    return buf.getvalue()


def extract_tar_bytes(data: bytes, destination: Path) -> None:
    """Unpack into `destination`. The "data" filter rejects absolute paths, `..` escapes, device
    files and links that point outside the destination."""
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        tar.extractall(destination, filter="data")
