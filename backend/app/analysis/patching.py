"""A strict unified-diff applier.

Agents (and our own fix generators) propose changes as unified diffs. The orchestrator applies
them with this tool, which is deliberately unforgiving: it never guesses. A hunk applies only if
its context and removed lines match the file exactly at the stated position, and a patch may
only touch files that already exist (or create new ones) inside the project directory.
"""

import difflib
import re
from dataclasses import dataclass
from pathlib import Path

MAX_PATCH_BYTES = 200_000
MAX_FILE_BYTES = 2_000_000
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PROTECTED = (".git",)
_IGNORED_HEADERS = ("diff ", "index ", "new file mode")
_UNSUPPORTED_HEADERS = ("rename ", "similarity", "old mode", "new mode", "deleted file")


class PatchError(Exception):
    """The patch is malformed, unsafe, or does not apply exactly."""


@dataclass
class _Hunk:
    old_start: int
    old_count: int
    lines: list[str]  # each starts with ' ', '+' or '-'


@dataclass
class _FilePatch:
    path: str
    is_new: bool
    hunks: list[_Hunk]


def apply_patch(patch: str, root: Path, *, lenient: bool = False) -> list[str]:
    """Apply `patch` under `root`. Returns the paths changed. All-or-nothing: if anything fails,
    nothing is written.

    `lenient` is for patches written by a model, which often get the line counts in hunk headers
    and the starting line numbers wrong. It recounts the lines of each hunk and, if a hunk is not
    at its stated line, looks for it elsewhere in the file. The context and removed lines must
    still match exactly, in exactly one place, so it never guesses at content.
    """
    if len(patch.encode()) > MAX_PATCH_BYTES:
        raise PatchError("patch is too large")
    file_patches = _parse(patch, lenient)
    if not file_patches:
        raise PatchError("patch contains no changes")

    root = root.resolve()
    staged: dict[Path, str] = {}
    for fp in file_patches:
        target = _safe_target(root, fp.path)
        if fp.path in {p.path for p in file_patches if p is not fp}:
            raise PatchError(f"{fp.path} appears twice in one patch")
        if fp.is_new:
            if target.exists():
                raise PatchError(f"{fp.path} already exists but the patch creates it")
            original: list[str] = []
        else:
            if target.is_symlink() or not target.is_file():
                raise PatchError(f"{fp.path} does not exist")
            if target.stat().st_size > MAX_FILE_BYTES:
                raise PatchError(f"{fp.path} is too large to patch")
            with open(target, encoding="utf-8", newline="") as handle:  # keep CRLF as it is
                original = _split_lines(handle.read())
        staged[target] = "".join(_apply_hunks(fp, original, lenient))

    for target, content in staged.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
    return [fp.path for fp in file_patches]


def inspect_patch(patch: str, *, lenient: bool = False) -> list[tuple[str, bool, list[str]]]:
    """Parse a patch without applying it: for each file, its path, whether it is created, and the
    lines it adds. Raises `PatchError` if it is malformed. Used to vet a patch before applying."""
    if len(patch.encode()) > MAX_PATCH_BYTES:
        raise PatchError("patch is too large")
    return [
        (
            fp.path,
            fp.is_new,
            [row[1:] for hunk in fp.hunks for row in hunk.lines if row.startswith("+")],
        )
        for fp in _parse(patch, lenient)
    ]


# ---- parsing --------------------------------------------------------------------------------


def _parse(patch: str, lenient: bool = False) -> list[_FilePatch]:
    lines = patch.split("\n")  # not splitlines(): patch lines may contain form feeds, etc.
    if lines and lines[-1] == "":
        lines.pop()
    result: list[_FilePatch] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- "):
            if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
                raise PatchError("expected '+++' line after '---'")
            old_path, new_path = _strip(line[4:]), _strip(lines[i + 1][4:])
            if old_path == "/dev/null":
                path, is_new = new_path, True
            elif new_path == "/dev/null":
                raise PatchError("deleting files is not allowed")
            elif old_path != new_path:
                raise PatchError("renaming files is not allowed")
            else:
                path, is_new = new_path, False
            hunks, i = _parse_hunks(lines, i + 2, lenient)
            if not hunks:
                raise PatchError(f"no hunks for {path}")
            result.append(_FilePatch(path, is_new, hunks))
        elif line.startswith(_UNSUPPORTED_HEADERS):
            raise PatchError(f"unsupported patch feature: {line.split()[0]}")
        elif line.startswith(_IGNORED_HEADERS):
            i += 1  # harmless git header lines
        elif line.strip() == "" or line.startswith("\\"):
            i += 1
        else:
            raise PatchError(f"unexpected line outside a hunk: {line[:60]!r}")
    return result


def _strip(path: str) -> str:
    path = path.split("\t")[0].strip()
    if path == "/dev/null":
        return path
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def _is_file_header(lines: list[str], i: int) -> bool:
    return (
        lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")
    ) or lines[i].startswith("diff ")


def _parse_hunk_by_structure(lines: list[str], i: int) -> tuple[list[str], int, int, int]:
    """Read a hunk's lines up to the next hunk or file header, ignoring the counts in its header.
    A blank line inside a hunk is a blank context line (models often drop its leading space)."""
    body: list[str] = []
    while i < len(lines):
        row = lines[i]
        if _HUNK.match(row) or _is_file_header(lines, i):
            break
        if row.startswith("\\"):
            i += 1
            continue
        if row == "":
            # Blank lines before the next header (or the end) are spacing between patches;
            # a blank line anywhere else in the hunk is a blank context line.
            k = i
            while k < len(lines) and lines[k] == "":
                k += 1
            if k >= len(lines) or _HUNK.match(lines[k]) or _is_file_header(lines, k):
                i = k
                break
            row = " "
        if row[0] not in " +-":
            break
        body.append(row)
        i += 1
    old = sum(1 for r in body if r[0] in " -")
    new = sum(1 for r in body if r[0] in " +")
    return body, old, new, i


def _parse_hunks(lines: list[str], i: int, lenient: bool = False) -> tuple[list[_Hunk], int]:
    hunks: list[_Hunk] = []
    while i < len(lines) and (m := _HUNK.match(lines[i])):
        if lenient:
            old_start = int(m.group(1))
            body, old_count, _new, i = _parse_hunk_by_structure(lines, i + 1)
            if not body:
                raise PatchError("a hunk has no lines")
            hunks.append(_Hunk(old_start, old_count, body))
            continue
        old_start, old_count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
        new_count = int(m.group(4) if m.group(4) is not None else 1)
        i += 1
        body: list[str] = []
        seen_old = seen_new = 0
        while i < len(lines) and (seen_old < old_count or seen_new < new_count):
            row = lines[i]
            if row.startswith("\\"):  # "\ No newline at end of file"
                i += 1
                continue
            if not row or row[0] not in " +-":
                raise PatchError("hunk ended before its line counts were satisfied")
            body.append(row)
            if row[0] in " -":
                seen_old += 1
            if row[0] in " +":
                seen_new += 1
            i += 1
        if seen_old != old_count or seen_new != new_count:
            raise PatchError("hunk line counts do not match its header")
        while i < len(lines) and lines[i].startswith("\\"):
            i += 1
        hunks.append(_Hunk(old_start, old_count, body))
    return hunks, i


# ---- applying -------------------------------------------------------------------------------


def _matches_at(original: list[str], pos: int, expected: list[str]) -> bool:
    if pos < 0 or pos + len(expected) > len(original):
        return False
    return all(original[pos + k].rstrip("\r\n") == text for k, text in enumerate(expected))


def _apply_hunks(fp: _FilePatch, original: list[str], lenient: bool = False) -> list[str]:
    newline = "\r\n" if original and original[0].endswith("\r\n") else "\n"
    out: list[str] = []
    cursor = 0  # index into `original`
    for hunk in fp.hunks:
        start = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        if fp.is_new:
            start = 0
        expected = [row[1:] for row in hunk.lines if row[0] in " -"]
        if lenient and not fp.is_new and expected and not _matches_at(original, start, expected):
            found = [
                p
                for p in range(cursor, len(original) - len(expected) + 1)
                if _matches_at(original, p, expected)
            ]
            if len(found) != 1:
                raise PatchError(
                    f"{fp.path}: the lines to change "
                    + ("were not found" if not found else "appear in more than one place")
                )
            start = found[0]
        if start < cursor or start > len(original):
            raise PatchError(f"hunks for {fp.path} overlap or fall outside the file")
        out.extend(original[cursor:start])
        pos = start
        for row in hunk.lines:
            tag, text = row[0], row[1:]
            if tag in " -":
                if pos >= len(original) or original[pos].rstrip("\r\n") != text:
                    raise PatchError(
                        f"{fp.path}: line {pos + 1} does not match the patch "
                        f"(expected {text[:60]!r})"
                    )
                if tag == " ":
                    out.append(original[pos])
                pos += 1
            else:
                if out and not out[-1].endswith("\n"):  # file had no trailing newline
                    out[-1] += newline
                out.append(text + newline)
        cursor = pos
    out.extend(original[cursor:])
    return out


def _split_lines(text: str) -> list[str]:
    """Split on `\\n` only, as git does. (`str.splitlines` also splits on form feeds and
    Unicode separators, which would make line numbers disagree with the patch.)"""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _safe_target(root: Path, rel: str) -> Path:
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise PatchError(f"unsafe path: {rel!r}")
    parts = rel.split("/")
    if ".." in parts or "." in parts or parts[0] in _PROTECTED:
        raise PatchError(f"unsafe path: {rel!r}")
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise PatchError(f"path escapes the project: {rel!r}")
    # no symlinked directory component may lead outside the project
    probe = root
    for part in parts[:-1]:
        probe = probe / part
        if probe.is_symlink():
            raise PatchError(f"path goes through a symlink: {rel!r}")
    return target


def make_unified_diff(path: str, old: str | None, new: str) -> str:
    """A unified diff that `apply_patch` accepts. `old=None` means the file is being created.

    Lines are split without their endings: `difflib` glues diff lines together when a source
    line has no trailing newline.
    """
    old_lines = [] if old is None else old.split("\n")
    new_lines = new.split("\n")
    if old_lines and old_lines[-1] == "":
        old_lines.pop()
    if new_lines and new_lines[-1] == "":
        new_lines.pop()
    header_old = "/dev/null" if old is None else f"a/{path}"
    lines = difflib.unified_diff(old_lines, new_lines, header_old, f"b/{path}", lineterm="")
    return "\n".join(lines) + "\n"
