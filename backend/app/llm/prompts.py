"""Prompts live in `backend/prompts/{role}/{version}.md`. The version is recorded on every step
row, so a change in behaviour can be traced to a change in a prompt."""

import re
from pathlib import Path

from app.llm.errors import LlmConfigError

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def load_prompt(role: str, version: str, root: Path | None = None) -> str:
    """The text of one prompt version. Names are checked so they cannot point outside the folder."""
    if not _NAME.match(role) or not _NAME.match(version) or ".." in version or ".." in role:
        raise LlmConfigError("Prompt role and version must be plain names.")
    path = (root or PROMPTS_DIR) / role / f"{version}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LlmConfigError(f"No prompt '{version}' for role '{role}'.") from exc
    if not text.strip():
        raise LlmConfigError(f"Prompt '{version}' for role '{role}' is empty.")
    return text
