"""Build the files of one eval case: copy its base, delete what it removes, lay its own files on
top. Cases are overlays, so a fixture only contains what differs from its base."""

import shutil
from pathlib import Path

from app.evals.spec import CaseSpec, SpecError

_IGNORED = shutil.ignore_patterns("node_modules", ".git", "__pycache__")


def materialize(case: CaseSpec, evals_root: Path, destination: Path) -> Path:
    """Write the case's project into `destination` (which must not exist) and return it."""
    if destination.exists():
        raise SpecError(f"{destination} already exists")
    if case.base is not None:
        shutil.copytree(evals_root / case.base, destination, ignore=_IGNORED, symlinks=False)
    else:
        destination.mkdir(parents=True)
    root = destination.resolve()
    for rel in case.remove:
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.exists():
            raise SpecError(f"case {case.name!r}: cannot remove {rel!r}")
        shutil.rmtree(target) if target.is_dir() else target.unlink()
    own = evals_root / "cases" / case.source_name
    if own.is_dir():
        shutil.copytree(own, destination, ignore=_IGNORED, dirs_exist_ok=True, symlinks=False)
    return destination
