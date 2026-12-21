"""models.yaml: providers, roles, token budget and prices. Loaded once and validated, so a typo
fails at startup with a clear message instead of in the middle of a run."""

from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.llm.errors import LlmConfigError

DEFAULT_MODELS_PATH = Path(__file__).resolve().parents[2] / "models.yaml"

ReasoningEffort = Literal["minimal", "low", "medium", "high", "xhigh", "max"]


class ProviderConfig(BaseModel):
    sdk: Literal["openai"]
    base_url_env: str
    default_base_url: str | None = None
    api_key_env: str
    structured_output: bool = True


class RoleConfig(BaseModel):
    provider: str
    model: str
    max_output_tokens: int = Field(gt=0)
    reasoning_effort: ReasoningEffort | None = None
    fallback: str | None = None
    escalate_to: str | None = None


class LongContextPrice(BaseModel):
    over_input_tokens: int = Field(gt=0)
    input_per_mtok: Decimal = Field(ge=0)
    output_per_mtok: Decimal = Field(ge=0)


class ModelPrice(BaseModel):
    input_per_mtok: Decimal = Field(ge=0)
    output_per_mtok: Decimal = Field(ge=0)
    long_context: LongContextPrice | None = None


class Budgets(BaseModel):
    max_tokens_per_run: int = Field(gt=0)


class ModelsConfig(BaseModel):
    providers: dict[str, ProviderConfig]
    roles: dict[str, RoleConfig]
    budgets: Budgets
    pricing: dict[str, ModelPrice] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _references_exist(self) -> "ModelsConfig":
        for name, role in self.roles.items():
            if role.provider not in self.providers:
                raise ValueError(f"role '{name}' uses unknown provider '{role.provider}'")
            for other in (role.fallback, role.escalate_to):
                if other is not None and other not in self.roles:
                    raise ValueError(f"role '{name}' points at unknown role '{other}'")
        return self


def load_models_config(path: Path | None = None) -> ModelsConfig:
    """Read and validate models.yaml. Raises LlmConfigError with a readable reason."""
    path = path or DEFAULT_MODELS_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LlmConfigError(f"Cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise LlmConfigError(f"{path} is not valid YAML") from exc
    try:
        return ModelsConfig.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}"
            for e in exc.errors(include_input=False)
        )
        raise LlmConfigError(f"{path} is invalid: {problems}") from exc
