"""The analysis result: what the repo is, how to build it, what we would change, and whether we
can deploy it at all. Stored in `analysis_cache` and shown to the user for approval."""

import re
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator

PUBLIC_ENV_PREFIXES = ("VITE_", "NEXT_PUBLIC_", "PUBLIC_", "REACT_APP_")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_REL_PATH = re.compile(r"^[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)*$")


def is_public_env_name(name: str) -> bool:
    """A well-formed variable name that starts with a public prefix and has something after it."""
    if not _ENV_NAME.match(name):
        return False
    return any(name.startswith(p) and len(name) > len(p) for p in PUBLIC_ENV_PREFIXES)


def is_safe_relative_path(path: str) -> bool:
    """A normal relative path with no `..`, no absolute root and no shell-special characters."""
    return bool(_SAFE_REL_PATH.match(path)) and ".." not in path.split("/") and path != ".git"


class Framework(StrEnum):
    VITE = "vite"
    NEXT = "next"
    ASTRO = "astro"
    CRA = "create-react-app"
    PLAIN_HTML = "plain-html"
    UNKNOWN = "unknown"


class PackageManager(StrEnum):
    NPM = "npm"
    PNPM = "pnpm"
    YARN = "yarn"
    NONE = "none"  # plain HTML: nothing to install


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Fix(BaseModel):
    """One proposed change, shown in plain language and applied only if the user approves it."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    title: str
    description: str  # plain language: what changes and why
    patch: str  # unified diff, applied with the strict patch tool


class AnalysisPlan(BaseModel):
    framework: Framework = Framework.UNKNOWN
    package_manager: PackageManager = PackageManager.NONE
    install_command: str | None = None
    build_command: str | None = None
    output_dir: str | None = None
    required_public_env_vars: list[str] = Field(default_factory=list)
    proposed_fixes: list[Fix] = Field(default_factory=list)
    confidence: Confidence = Confidence.LOW
    unsupported_reason: str | None = None
    notes: list[str] = Field(default_factory=list)  # things worth telling the user

    @property
    def supported(self) -> bool:
        return self.unsupported_reason is None

    @field_validator("required_public_env_vars")
    @classmethod
    def _public_only(cls, names: list[str]) -> list[str]:
        for name in names:
            if not is_public_env_name(name):
                raise ValueError(f"{name!r} is not a public environment variable name")
        return names

    @field_validator("output_dir")
    @classmethod
    def _safe_output(cls, value: str | None) -> str | None:
        if value is not None and value != "." and not is_safe_relative_path(value):
            raise ValueError("output_dir must be a plain relative path")
        return value


class PlanApproval(BaseModel):
    """What the user sends when approving: which fixes to apply, and values for public env vars."""

    fix_ids: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("env")
    @classmethod
    def _env_ok(cls, env: dict[str, str]) -> dict[str, str]:
        for name, value in env.items():
            if not is_public_env_name(name):
                raise ValueError(f"{name!r} is not a public environment variable name")
            if "\n" in value or "\x00" in value or len(value) > 2000:
                raise ValueError(f"value for {name} is not acceptable")
        return env


class ApprovalError(ValueError):
    """The approval does not match the plan it claims to approve."""


def check_approval(plan: AnalysisPlan, approval: PlanApproval) -> None:
    """Reject approvals that name fixes or variables the plan never offered."""
    offered = {fix.id for fix in plan.proposed_fixes}
    unknown = set(approval.fix_ids) - offered
    if unknown:
        raise ApprovalError(f"unknown fixes: {sorted(unknown)}")
    if len(set(approval.fix_ids)) != len(approval.fix_ids):
        raise ApprovalError("a fix was listed twice")
    extra = set(approval.env) - set(plan.required_public_env_vars)
    if extra:
        raise ApprovalError(f"variables the project does not use: {sorted(extra)}")
