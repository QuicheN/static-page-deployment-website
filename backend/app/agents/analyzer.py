"""The analyzer agent: a second opinion when deterministic analysis is not sure how to build.

It is called only for a supported project whose plan has LOW confidence. The model proposes the
framework, commands and output folder; deterministic code then checks every field against the
same rules the build step enforces, and caps the result at MEDIUM confidence so the user always
reviews it at the plan gate. Deterministic code alone decides UNSUPPORTED and proposes fixes.
"""

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from app.agents.common import file_tree, read_repo_file, untrusted
from app.analysis.commands import is_allowed_build, is_allowed_install
from app.analysis.models import (
    AnalysisPlan,
    Confidence,
    Framework,
    PackageManager,
    is_public_env_name,
    is_safe_relative_path,
)
from app.llm import LlmGateway, Usage, UsageMeter

ROLE = "analyzer"
PROMPT_VERSION = "v2"  # v2: shows the script the build command runs; low only when truly unsure

_CONFIG_FILES = (
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mjs",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
    "astro.config.mjs",
    "astro.config.ts",
    "svelte.config.js",
    "nuxt.config.ts",
    "vue.config.js",
    "angular.json",
    "webpack.config.js",
    "rollup.config.js",
    "gatsby-config.js",
    "tsconfig.json",
)
_README_NAMES = ("README.md", "readme.md", "README.markdown", "README.txt", "README")
_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")


class AnalyzerAnswer(BaseModel):
    """What the model is asked to return. Every field is checked before it reaches the plan."""

    framework: Framework = Framework.UNKNOWN
    package_manager: PackageManager = PackageManager.NONE
    install_command: str | None = Field(default=None, max_length=80)
    build_command: str | None = Field(default=None, max_length=80)
    output_dir: str | None = Field(default=None, max_length=80)
    required_public_env_vars: list[str] = Field(default_factory=list, max_length=20)
    confidence: Confidence = Confidence.LOW
    notes: list[str] = Field(default_factory=list, max_length=5)


_SCRIPT_FILE = re.compile(
    r"(?:^|[\s;&|])(?:node|tsx|ts-node|bun|deno run)\s+(?:--?\S+\s+)*"
    r"([A-Za-z0-9_./-]+\.(?:js|mjs|cjs|ts|mts))\b"
)


def _build_script_files(package: str | None) -> list[str]:
    """Project files that the build script runs directly (`node build.js`), so the model can see
    where a custom build writes its output. Names are checked by `read_repo_file`."""
    try:
        scripts = json.loads(package or "{}").get("scripts", {})
    except (ValueError, AttributeError):
        return []
    command = scripts.get("build") if isinstance(scripts, dict) else None
    if not isinstance(command, str):
        return []
    return list(dict.fromkeys(_SCRIPT_FILE.findall(command)))[:2]


def build_messages(root: Path, deterministic: AnalysisPlan) -> list[dict[str, str]]:
    """The user message: what code already found, then the repository's files as untrusted data."""
    root = root.resolve()
    found = [
        f"framework: {deterministic.framework.value}",
        f"package manager: {deterministic.package_manager.value}",
        f"install command: {deterministic.install_command or 'not found'}",
        f"build command: {deterministic.build_command or 'not found'}",
        f"output folder: {deterministic.output_dir or 'not found'}",
        "lockfiles present: "
        + (", ".join(n for n in _LOCKFILES if (root / n).is_file()) or "none"),
    ]
    parts = [
        "Our own checks found this (they were not sure):\n" + "\n".join(found),
        untrusted("file list", file_tree(root), limit=8000),
    ]
    package = read_repo_file(root, "package.json", limit=8000)
    if package is not None:
        parts.append(untrusted("package.json", package, limit=8000))
    for name in _build_script_files(package):
        text = read_repo_file(root, name, limit=3000)
        if text is not None:
            parts.append(untrusted(f"{name} (run by the build script)", text, limit=3000))
    for name in _CONFIG_FILES[:-1]:
        text = read_repo_file(root, name, limit=3000)
        if text is not None:
            parts.append(untrusted(name, text, limit=3000))
    for name in _README_NAMES:
        text = read_repo_file(root, name, limit=3000)
        if text is not None:
            parts.append(untrusted(name, text, limit=3000))
            break
    return [{"role": "user", "content": "\n\n".join(parts)}]


def merge_answer(base: AnalysisPlan, answer: AnalyzerAnswer) -> AnalysisPlan:
    """Fold the model's answer into the deterministic plan, keeping only what passes the same
    checks the build step uses. Anything refused is dropped and mentioned in the notes."""
    data = base.model_dump()
    notes = list(base.notes)
    refused: list[str] = []

    if answer.framework != Framework.UNKNOWN:
        data["framework"] = answer.framework
    if answer.package_manager != PackageManager.NONE or answer.framework == Framework.PLAIN_HTML:
        data["package_manager"] = answer.package_manager

    if answer.install_command is not None:
        if is_allowed_install(answer.install_command):
            data["install_command"] = answer.install_command
        else:
            refused.append("an install command")
    if answer.build_command is not None:
        if is_allowed_build(answer.build_command):
            data["build_command"] = answer.build_command
        else:
            refused.append("a build command")
    if answer.output_dir is not None:
        out = answer.output_dir.strip().removesuffix("/")  # "dist/" is fine, "/dist" is not
        plain = data["framework"] == Framework.PLAIN_HTML
        if (plain and answer.output_dir == ".") or (out and is_safe_relative_path(out)):
            data["output_dir"] = "." if plain and answer.output_dir == "." else out
        else:
            refused.append("an output folder")

    public = [n for n in answer.required_public_env_vars if is_public_env_name(n)]
    data["required_public_env_vars"] = sorted({*base.required_public_env_vars, *public})

    if refused:
        notes.append(
            "The AI helper suggested " + " and ".join(refused) + " that we do not allow, so it "
            "was ignored."
        )
    notes.append("The build settings below were worked out with AI help. Please check them.")
    notes += [n.strip()[:300] for n in answer.notes if n.strip()]

    complete = bool(data["output_dir"]) and (
        data["framework"] == Framework.PLAIN_HTML or bool(data["build_command"])
    )
    capped = min(answer.confidence, Confidence.MEDIUM, key=_RANK.__getitem__)
    # A framework we have no name for (rollup, parcel, a custom script) is fine as long as the
    # build command and output folder both passed our checks.
    data["confidence"] = capped if complete else Confidence.LOW
    data["notes"] = notes
    return AnalysisPlan.model_validate(data)


_RANK = {Confidence.LOW: 0, Confidence.MEDIUM: 1, Confidence.HIGH: 2}


async def run_analyzer(
    gateway: LlmGateway, meter: UsageMeter, root: Path, deterministic: AnalysisPlan
) -> tuple[AnalysisPlan, Usage]:
    """Ask the model, then merge. Raises the gateway's errors; the caller decides what they mean."""
    answer, usage = await gateway.run(
        ROLE, build_messages(root, deterministic), AnalyzerAnswer, PROMPT_VERSION, meter=meter
    )
    return merge_answer(deterministic, answer), usage
