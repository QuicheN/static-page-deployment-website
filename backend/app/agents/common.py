"""Helpers shared by the agents. The one rule behind all of them: anything that comes from the
user's repository (file contents, build logs, file names) is untrusted data. It is wrapped so the
model can tell it from our instructions, secrets are scrubbed, and the size is bounded."""

import os
from pathlib import Path

from app.core.redaction import redact

_SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", "out", ".astro", ".svelte-kit"}
_CLOSE_TAG = "</untrusted>"
MAX_TREE_ENTRIES = 300
MAX_TREE_DEPTH = 4


def untrusted(label: str, text: str, limit: int = 6000, keep: str = "head") -> str:
    """Wrap repository-derived text for a prompt. `keep="tail"` keeps the end (for logs, where the
    error is at the bottom). The closing tag is neutralised so the text cannot break out."""
    cleaned = redact(text).replace(_CLOSE_TAG, "[/untrusted]")
    if len(cleaned) > limit:
        cleaned = (
            ("...[trimmed]\n" + cleaned[-limit:])
            if keep == "tail"
            else (cleaned[:limit] + "\n[trimmed]...")
        )
    safe_label = "".join(c for c in label if c.isalnum() or c in " ._-/")[:80]
    return f'<untrusted source="{safe_label}">\n{cleaned}\n{_CLOSE_TAG}'


def is_secret_file(rel: str) -> bool:
    """Files that must never be shown to a model, whatever their size."""
    name = rel.rsplit("/", 1)[-1].lower()
    return (
        name.startswith(".env")
        or name in {".npmrc", ".yarnrc", ".yarnrc.yml", "id_rsa", "id_ed25519"}
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
    )


def read_repo_file(root: Path, rel: str, limit: int = 20_000) -> str | None:
    """A text file from the project, or None if it is missing, a symlink, outside the project,
    too large, binary, or a secret file."""
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel or is_secret_file(rel):
        return None
    parts = rel.split("/")
    if ".." in parts or ".git" in parts or "node_modules" in parts:
        return None
    root = root.resolve()
    path = root / rel
    try:
        probe = root
        for part in parts:
            probe = probe / part
            if probe.is_symlink():
                return None
        if not path.is_file() or not path.resolve().is_relative_to(root):
            return None
        if path.stat().st_size > limit * 4:
            return None
        data = path.read_bytes()[:limit]
    except OSError:
        return None
    if b"\x00" in data:
        return None
    return data.decode("utf-8", errors="replace")


def file_tree(root: Path) -> str:
    """A bounded listing of the project's files, one path per line (secret files left out)."""
    root = root.resolve()
    lines: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        depth = len(rel_dir.parts)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _SKIP_DIRS
            and not (Path(dirpath) / d).is_symlink()
            and depth < MAX_TREE_DEPTH
        )
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix()
            if is_secret_file(rel) or (Path(dirpath) / name).is_symlink():
                continue
            lines.append(rel)
            if len(lines) >= MAX_TREE_ENTRIES:
                lines.append("[more files not shown]")
                return "\n".join(lines)
    return "\n".join(lines)
