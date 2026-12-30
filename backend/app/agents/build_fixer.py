"""The build fixer agent: reads a failed build log, may look at a few project files, and proposes
one small patch. It never touches the project itself. Everything it returns is vetted here and
then applied by the strict patch tool in the build step, which re-runs the build.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.agents.common import file_tree, read_repo_file, untrusted
from app.analysis.models import Confidence
from app.analysis.patching import PatchError, inspect_patch
from app.llm import LlmGateway, UsageMeter

ROLE = "build_fixer"
PROMPT_VERSION = "v3"  # v2: file list in the first message. v3: never bypass a missing secret
MAX_ROUNDS = 4  # model turns per proposal: some file reads, then a fix
MAX_FILES_READ = 10
MAX_FILE_CHARS = 8000
MAX_PATCH_CHARS = 20_000
MAX_FILES_IN_PATCH = 5

_PROTECTED_NAMES = {
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
}
_BUILD_CONFIG = re.compile(
    r"(^|/)(scripts/.*|[^/]*\.config\.[cm]?[jt]s|\.babelrc[^/]*|postcss[^/]*)$"
)
_NETWORK = re.compile(
    r"https?://|\bcurl\b|\bwget\b|child_process|\bexecSync\b|\bspawn(Sync)?\b|\bfetch\s*\("
    r"|XMLHttpRequest|['\"](node:)?https?['\"]|\bnet\.connect\b|\bnpx\b|\bnpm\s+(i|install)\b",
    re.IGNORECASE,
)


class FixerTurn(BaseModel):
    """One model answer. Which fields matter depends on `action`."""

    action: Literal["read_files", "propose_fix", "give_up"]
    files: list[str] = Field(default_factory=list, max_length=MAX_FILES_READ)
    diagnosis: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=1500)
    patch: str = Field(default="", max_length=MAX_PATCH_CHARS)
    confidence: Confidence = Confidence.LOW


class BuildFix(BaseModel):
    diagnosis: str
    title: str
    description: str
    patch: str
    confidence: Confidence


@dataclass(frozen=True)
class NoFix:
    """The agent has nothing safe to apply. `diagnosis` is still worth showing to the user."""

    diagnosis: str
    reason: str


@dataclass(frozen=True)
class FixAttempt:
    """What an earlier try did, shown to the model so it does not repeat itself."""

    diagnosis: str
    patch: str
    outcome: str


class UnsafeFix(ValueError):
    """The proposed patch breaks a rule about what a fix may touch."""


def vet_patch(patch: str) -> list[str]:
    """Check a proposed patch against the rules and return the paths it touches. Raises
    `UnsafeFix`. (Whether it applies is the patch tool's job.)"""
    try:
        files = inspect_patch(patch, lenient=True)  # a model wrote it; see apply_patch
    except PatchError as exc:
        raise UnsafeFix(f"the patch is not valid: {exc}") from exc
    if len(files) > MAX_FILES_IN_PATCH:
        raise UnsafeFix(f"the patch touches more than {MAX_FILES_IN_PATCH} files")
    for path, _is_new, added in files:
        parts = path.split("/")
        name = parts[-1]
        if (
            name in _PROTECTED_NAMES
            or name.startswith(".env")
            or parts[0] in {".github", ".git", ".husky"}
            or "node_modules" in parts
        ):
            raise UnsafeFix(f"{path} is not a file we change automatically")
        if _BUILD_CONFIG.search(path) and any(_NETWORK.search(line) for line in added):
            raise UnsafeFix(f"the change to {path} adds a network call or a command")
    return [path for path, _, _ in files]


def _opening_message(command: str, log_tail: str, previous: list[FixAttempt], tree: str) -> str:
    parts = [
        f"The build command `{command}` failed. This is the end of its log.",
        untrusted("build log", log_tail, limit=5000, keep="tail"),
        "The project's files (names only; ask to read the ones you need):",
        untrusted("file list", tree, limit=4000),
    ]
    if previous:
        tried = []
        for n, attempt in enumerate(previous, 1):
            tried.append(
                f"Attempt {n}: diagnosis: {attempt.diagnosis}\nOutcome: {attempt.outcome}\n"
                + untrusted(f"attempt {n} patch", attempt.patch, limit=1500)
            )
        parts.append(
            "Earlier attempts in this run (the files already contain them):\n\n"
            + "\n\n".join(tried)
        )
    return "\n\n".join(parts)


async def propose_fix(
    gateway: LlmGateway,
    meter: UsageMeter,
    root: Path,
    command: str,
    log_tail: str,
    previous: list[FixAttempt],
) -> BuildFix | NoFix:
    """Ask for a fix, serving the model's file requests from `root` (at most ten files in total).
    Raises the gateway's errors."""
    conversation: list[dict[str, str]] = [
        {
            "role": "user",
            "content": _opening_message(command, log_tail, previous, file_tree(root)),
        }
    ]
    seen: set[str] = set()
    last_diagnosis = ""
    for round_number in range(1, MAX_ROUNDS + 1):
        turn, _ = await gateway.run(ROLE, conversation, FixerTurn, PROMPT_VERSION, meter=meter)
        last_diagnosis = turn.diagnosis or last_diagnosis

        if turn.action == "give_up":
            return NoFix(turn.diagnosis or "The AI helper could not find a fix.", "gave_up")

        if turn.action == "propose_fix":
            if turn.confidence == Confidence.LOW:
                return NoFix(turn.diagnosis, "low_confidence")
            if not turn.patch.strip():
                return NoFix(turn.diagnosis, "empty_patch")
            try:
                vet_patch(turn.patch)
            except UnsafeFix as exc:
                return NoFix(turn.diagnosis, f"refused: {exc}")
            return BuildFix(
                diagnosis=turn.diagnosis,
                title=turn.title.strip() or "Fix the build",
                description=turn.description.strip() or turn.diagnosis,
                patch=turn.patch if turn.patch.endswith("\n") else turn.patch + "\n",
                confidence=turn.confidence,
            )

        # read_files: serve what we may, within the budget, then let the model continue
        wanted = [f for f in dict.fromkeys(turn.files) if f not in seen]
        room = MAX_FILES_READ - len(seen)
        blocks: list[str] = []
        for rel in wanted[: max(room, 0)]:
            seen.add(rel)
            text = read_repo_file(root, rel, limit=MAX_FILE_CHARS)
            blocks.append(
                untrusted(rel, text, limit=MAX_FILE_CHARS)
                if text is not None
                else f"[{rel}: not available]"
            )
        if len(wanted) > room:
            blocks.append(f"[file limit reached: at most {MAX_FILES_READ} files can be read]")
        if round_number == MAX_ROUNDS - 1:
            blocks.append("This is your last chance: propose a fix or give up now.")
        conversation += [
            {"role": "assistant", "content": turn.model_dump_json(exclude_defaults=True)},
            {"role": "user", "content": "\n\n".join(blocks) or "[no new files]"},
        ]
    return NoFix(last_diagnosis, "no_answer")
