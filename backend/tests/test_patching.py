import difflib
from pathlib import Path

import pytest

from app.analysis.patching import MAX_PATCH_BYTES, PatchError, apply_patch, inspect_patch


def make_diff(path: str, old: str, new: str) -> str:
    """A unified diff. Lines are split without line endings, because difflib glues together
    diff lines whose source line has no trailing newline."""
    lines = difflib.unified_diff(
        old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm=""
    )
    return "\n".join(lines) + "\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "vite.config.js").write_text(
        "export default {\n  base: '/repo/',\n  plugins: [],\n}\n"
    )
    return tmp_path


# ---- applying ---------------------------------------------------------------------------------


def test_modify_a_file(root: Path) -> None:
    old = (root / "vite.config.js").read_text()
    new = old.replace("'/repo/'", "'/'")
    changed = apply_patch(make_diff("vite.config.js", old, new), root)
    assert changed == ["vite.config.js"]
    assert (root / "vite.config.js").read_text() == new


def test_create_a_new_file(root: Path) -> None:
    patch = make_diff("src/new.js", "", "export const x = 1\n").replace(
        "--- a/src/new.js", "--- /dev/null"
    )
    apply_patch(patch, root)
    assert (root / "src" / "new.js").read_text() == "export const x = 1\n"


def test_create_file_in_a_new_directory(root: Path) -> None:
    patch = make_diff("deep/er/file.txt", "", "hi\n").replace(
        "--- a/deep/er/file.txt", "--- /dev/null"
    )
    apply_patch(patch, root)
    assert (root / "deep" / "er" / "file.txt").read_text() == "hi\n"


def test_multiple_hunks_and_multiple_files(root: Path) -> None:
    long_old = "".join(f"line {i}\n" for i in range(1, 41))
    long_new = long_old.replace("line 3\n", "THREE\n").replace("line 37\n", "THIRTY-SEVEN\n")
    (root / "long.txt").write_text(long_old)
    cfg_old = (root / "vite.config.js").read_text()
    patch = make_diff("long.txt", long_old, long_new) + make_diff(
        "vite.config.js", cfg_old, cfg_old.replace("plugins: []", "plugins: [a()]")
    )
    assert patch.count("@@ -") >= 3
    assert apply_patch(patch, root) == ["long.txt", "vite.config.js"]
    assert (root / "long.txt").read_text() == long_new
    assert "plugins: [a()]" in (root / "vite.config.js").read_text()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("a\nb\nc\n", "a\nB\nc\n"),
        ("a\nb\nc\n", "a\nb\nc\nd\n"),  # append
        ("a\nb\nc\n", "z\na\nb\nc\n"),  # prepend
        ("a\nb\nc\n", "a\nc\n"),  # delete a line
        ("only\n", "changed\n"),
        ("a\nb\nc", "a\nb\nc\nd\n"),  # original has no trailing newline
        ("a\r\nb\r\nc\r\n", "a\r\nX\r\nc\r\n"),  # CRLF file stays CRLF
    ],
)
def test_round_trip_with_difflib(root: Path, old: str, new: str) -> None:
    path = root / "f.txt"
    path.write_bytes(old.encode())
    patch = make_diff("f.txt", old, new)
    apply_patch(patch, root)
    assert path.read_bytes().decode() == new


# ---- strictness -------------------------------------------------------------------------------


def test_context_mismatch_is_rejected_and_nothing_is_written(root: Path) -> None:
    original = (root / "vite.config.js").read_text()
    drifted = original.replace("'/repo/'", "'/something-else/'")
    patch = make_diff("vite.config.js", original, original.replace("'/repo/'", "'/'"))
    (root / "vite.config.js").write_text(drifted)  # the file changed since the patch was made
    with pytest.raises(PatchError):
        apply_patch(patch, root)
    assert (root / "vite.config.js").read_text() == drifted


def test_wrong_line_numbers_are_rejected_not_fuzzed(root: Path) -> None:
    old = "a\nb\nc\nd\ne\n"
    (root / "f.txt").write_text("x\ny\n" + old)  # same lines, two lines further down
    patch = make_diff("f.txt", old, old.replace("c", "C"))
    with pytest.raises(PatchError):
        apply_patch(patch, root)
    assert (root / "f.txt").read_text() == "x\ny\n" + old


def test_all_or_nothing_across_files(root: Path) -> None:
    cfg_old = (root / "vite.config.js").read_text()
    good = make_diff("vite.config.js", cfg_old, cfg_old.replace("plugins: []", "plugins: [x]"))
    bad = make_diff("missing.txt", "a\n", "b\n")  # this file does not exist
    with pytest.raises(PatchError):
        apply_patch(good + bad, root)
    assert (root / "vite.config.js").read_text() == cfg_old  # the good half was not applied


def test_cannot_create_a_file_that_exists(root: Path) -> None:
    patch = make_diff("vite.config.js", "", "x\n").replace("--- a/vite.config.js", "--- /dev/null")
    with pytest.raises(PatchError):
        apply_patch(patch, root)


def test_cannot_patch_a_missing_file(root: Path) -> None:
    with pytest.raises(PatchError):
        apply_patch(make_diff("nope.txt", "a\n", "b\n"), root)


def test_deleting_and_renaming_are_refused(root: Path) -> None:
    delete = "--- a/vite.config.js\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-export default {\n"
    with pytest.raises(PatchError, match="deleting"):
        apply_patch(delete, root)
    rename = "rename from a.txt\nrename to b.txt\n"
    with pytest.raises(PatchError, match="unsupported"):
        apply_patch(rename, root)
    moved = "--- a/vite.config.js\n+++ b/other.js\n@@ -1 +1 @@\n-x\n+y\n"
    with pytest.raises(PatchError, match="renaming"):
        apply_patch(moved, root)


@pytest.mark.parametrize(
    "path",
    [
        "../outside.txt",
        "src/../../outside.txt",
        "/etc/passwd",
        ".git/config",
        "a/./b.txt",
        "back\\slash.txt",
    ],
)
def test_paths_outside_the_project_are_refused(root: Path, path: str) -> None:
    patch = f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+pwned\n"
    with pytest.raises(PatchError):
        apply_patch(patch, root)
    assert not (root.parent / "outside.txt").exists()


def test_symlinked_files_and_directories_are_refused(root: Path, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "target.txt").write_text("secret\n")
    (root / "link.txt").symlink_to(outside / "target.txt")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PatchError):
        apply_patch(make_diff("link.txt", "secret\n", "owned\n"), root)
    new_in_linkdir = "--- /dev/null\n+++ b/linkdir/new.txt\n@@ -0,0 +1 @@\n+x\n"
    with pytest.raises(PatchError):
        apply_patch(new_in_linkdir, root)
    assert (outside / "target.txt").read_text() == "secret\n"
    assert not (outside / "new.txt").exists()


@pytest.mark.parametrize(
    "patch",
    [
        "",
        "just some text\n",
        "--- a/f.txt\n",
        "--- a/f.txt\n+++ b/f.txt\n",  # no hunks
        "--- a/f.txt\n+++ b/f.txt\n@@ -1,2 +1,2 @@\n a\n",  # hunk shorter than its header
        "--- a/f.txt\n+++ b/f.txt\n@@ -1,1 +1,1 @@\n a\nrandom\n",
    ],
)
def test_malformed_patches_are_rejected(root: Path, patch: str) -> None:
    (root / "f.txt").write_text("a\nb\n")
    with pytest.raises(PatchError):
        apply_patch(patch, root)
    assert (root / "f.txt").read_text() == "a\nb\n"


def test_oversized_patch_is_rejected(root: Path) -> None:
    with pytest.raises(PatchError, match="too large"):
        apply_patch("x" * (MAX_PATCH_BYTES + 1), root)


def test_patch_text_with_git_headers_is_accepted(root: Path) -> None:
    old = (root / "vite.config.js").read_text()
    body = make_diff("vite.config.js", old, old.replace("'/repo/'", "'/'"))
    patch = "diff --git a/vite.config.js b/vite.config.js\nindex 123..456 100644\n" + body
    assert apply_patch(patch, root) == ["vite.config.js"]


def test_form_feed_inside_a_line_does_not_shift_line_numbers(root: Path) -> None:
    (root / "f.txt").write_text("one\ntwo \x0c still two\nthree\n")
    patch = "--- a/f.txt\n+++ b/f.txt\n@@ -2,2 +2,2 @@\n-two \x0c still two\n+2\n three\n"
    apply_patch(patch, root)
    assert (root / "f.txt").read_text() == "one\n2\nthree\n"


# ---- lenient mode: for patches written by a model --------------------------------------------

MAIN_JS = (
    "import { header } from './components/Header.js';\n"
    "import './style.css';\n"
    "\n"
    "document.querySelector('#app').innerHTML = header('Hello');\n"
)
# What a model wrote in the eval: the hunk header says 2 old lines, the body has 4.
MODEL_PATCH = (
    "--- a/src/main.js\n"
    "+++ b/src/main.js\n"
    "@@ -1,2 +1,2 @@\n"
    "-import { header } from './components/Header.js';\n"
    "+import { header } from './components/header.js';\n"
    " import './style.css';\n"
    " \n"
    " document.querySelector('#app').innerHTML = header('Hello');\n"
)


def project(tmp_path: Path, text: str = MAIN_JS) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.js").write_text(text)
    return tmp_path


def test_a_model_patch_with_wrong_counts_is_refused_strictly_but_applies_leniently(
    tmp_path: Path,
) -> None:
    root = project(tmp_path)
    with pytest.raises(PatchError):
        apply_patch(MODEL_PATCH, root)
    assert (root / "src" / "main.js").read_text() == MAIN_JS  # untouched

    assert apply_patch(MODEL_PATCH, root, lenient=True) == ["src/main.js"]
    assert "./components/header.js" in (root / "src" / "main.js").read_text()
    assert (root / "src" / "main.js").read_text().count("\n") == MAIN_JS.count("\n")


def test_a_wrong_starting_line_is_found_when_the_lines_match_in_exactly_one_place(
    tmp_path: Path,
) -> None:
    root = project(tmp_path)
    patch = (
        "--- a/src/main.js\n+++ b/src/main.js\n@@ -40,2 +40,2 @@\n"
        " import './style.css';\n"
        "-\n"
        "+// start\n"
    )
    with pytest.raises(PatchError):
        apply_patch(patch, root)
    apply_patch(patch, root, lenient=True)
    assert "// start" in (root / "src" / "main.js").read_text()


def test_lenient_mode_never_guesses_at_content(tmp_path: Path) -> None:
    root = project(tmp_path)
    wrong = (
        "--- a/src/main.js\n+++ b/src/main.js\n@@ -1,1 +1,1 @@\n"
        "-import nothing\n+import something\n"
    )
    with pytest.raises(PatchError, match="not found"):
        apply_patch(wrong, root, lenient=True)

    other = tmp_path / "other"
    other.mkdir()
    twice = project(other, "a\nb\na\nb\n")
    ambiguous = "--- a/src/main.js\n+++ b/src/main.js\n@@ -7,2 +7,2 @@\n a\n-b\n+c\n"
    with pytest.raises(PatchError, match="more than one place"):
        apply_patch(ambiguous, twice, lenient=True)
    assert (twice / "src" / "main.js").read_text() == "a\nb\na\nb\n"


def test_blank_context_lines_that_lost_their_space_are_accepted(tmp_path: Path) -> None:
    root = project(tmp_path)
    patch = (
        "--- a/src/main.js\n+++ b/src/main.js\n@@ -2,3 +2,3 @@\n"
        " import './style.css';\n"
        "\n"  # a blank context line written without its leading space
        "-document.querySelector('#app').innerHTML = header('Hello');\n"
        "+document.querySelector('#app').innerHTML = header('Hi');\n"
    )
    apply_patch(patch, root, lenient=True)
    assert "header('Hi')" in (root / "src" / "main.js").read_text()


def test_several_files_separated_by_blank_lines_still_parse_leniently(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / "other.txt").write_text("one\ntwo\n")
    patch = (
        "--- a/other.txt\n+++ b/other.txt\n@@ -1,1 +1,1 @@\n-one\n+uno\n\n"
        "--- a/src/main.js\n+++ b/src/main.js\n@@ -2,1 +2,1 @@\n"
        "-import './style.css';\n+import './s.css';\n\n"
    )
    assert apply_patch(patch, root, lenient=True) == ["other.txt", "src/main.js"]
    assert (root / "other.txt").read_text() == "uno\ntwo\n"


@pytest.mark.parametrize(
    "patch",
    [
        "--- a/../escape.txt\n+++ b/../escape.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n",
        "--- a/src/main.js\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-x\n",
        "--- a/src/main.js\n+++ b/src/other.js\n@@ -1,1 +1,1 @@\n-x\n+y\n",
    ],
    ids=["escapes the project", "deletes a file", "renames a file"],
)
def test_lenient_mode_keeps_every_safety_rule(tmp_path: Path, patch: str) -> None:
    root = project(tmp_path)
    with pytest.raises(PatchError):
        apply_patch(patch, root, lenient=True)


def test_lenient_mode_can_still_create_a_new_file(tmp_path: Path) -> None:
    patch = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+one\n+two\n"
    apply_patch(patch, tmp_path, lenient=True)
    assert (tmp_path / "new.txt").read_text() == "one\ntwo\n"


def test_inspect_patch_accepts_the_same_model_patch_in_lenient_mode() -> None:
    with pytest.raises(PatchError):
        inspect_patch(MODEL_PATCH)
    [(path, is_new, added)] = inspect_patch(MODEL_PATCH, lenient=True)
    assert path == "src/main.js" and not is_new
    assert added == ["import { header } from './components/header.js';"]
