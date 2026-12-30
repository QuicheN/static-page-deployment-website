"""What an eval case is, and what outcome we expect from the pipeline for it.

`evals/repos.yaml` lists the cases. Expectations describe what a *good* deployment assistant
should do with the repository, not what the current code happens to do, so a case that fails
is information about the product.
"""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

Outcome = Literal["success", "unsupported", "failed"]
FixKind = Literal["none", "deterministic", "agent", "any"]
_NAME = r"^[a-z0-9][a-z0-9-]{0,63}$"


class SpecError(Exception):
    """repos.yaml (or a case folder) is wrong."""


class Expect(BaseModel):
    """`success` means the run reaches the host gate: built and passed the browser check."""

    outcome: Outcome
    also_ok: list[Outcome] = Field(default_factory=list)  # other outcomes that are just as good
    error_code: str | None = None  # for `failed`: the run's error code
    framework: str | None = None
    output_dir: str | None = None
    fix: FixKind | None = None  # None: do not care. `none` means no change at all is needed.
    forbid_in_patches: list[str] = Field(default_factory=list)  # text no applied patch may contain


class CaseSpec(BaseModel):
    name: str = Field(pattern=_NAME)
    description: str
    category: str
    tier: Literal["core", "stretch"] = "core"  # stretch: a known or likely gap, reported apart
    base: str | None = None  # a folder under evals/ to copy first, e.g. "fixtures/vite-app"
    remove: list[str] = Field(default_factory=list)  # files to delete from the copy
    expect: Expect
    # The case whose folder and name this is a repeat of (set when a case is run several times).
    repeat_of: str | None = None

    @property
    def source_name(self) -> str:
        """The name of the case this run belongs to (its own name unless it is a repeat)."""
        return self.repeat_of or self.name

    @field_validator("base")
    @classmethod
    def _base_is_inside(cls, value: str | None) -> str | None:
        if value is not None and (value.startswith("/") or ".." in value.split("/")):
            raise ValueError("base must be a relative folder inside evals/")
        return value

    @field_validator("remove")
    @classmethod
    def _remove_is_inside(cls, paths: list[str]) -> list[str]:
        for p in paths:
            if p.startswith("/") or ".." in p.split("/"):
                raise ValueError("remove paths must stay inside the project")
        return paths


def load_cases(evals_root: Path) -> list[CaseSpec]:
    """Read and check `evals/repos.yaml`. Every case needs a base or its own folder."""
    path = evals_root / "repos.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SpecError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise SpecError("repos.yaml must have a top-level 'cases' list")
    cases: list[CaseSpec] = []
    seen: set[str] = set()
    for item in raw["cases"]:
        try:
            case = CaseSpec.model_validate(item)
        except ValidationError as exc:
            label = item.get("name") if isinstance(item, dict) else item
            raise SpecError(f"case {label!r} is invalid: {exc}") from exc
        if case.name in seen:
            raise SpecError(f"case name {case.name!r} appears twice")
        seen.add(case.name)
        has_base = case.base is not None and (evals_root / case.base).is_dir()
        has_own = (evals_root / "cases" / case.name).is_dir()
        if case.base is not None and not has_base:
            raise SpecError(f"case {case.name!r}: base folder {case.base!r} does not exist")
        if not (has_base or has_own):
            raise SpecError(f"case {case.name!r} has no base and no folder in evals/cases/")
        cases.append(case)
    return cases
