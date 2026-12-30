"""A fake model provider and a gateway builder for the LLM tests."""

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.llm.config import ModelsConfig
from app.llm.gateway import LlmGateway
from app.llm.providers.base import CompletionRequest, CompletionResponse, LlmProvider


class Answer(BaseModel):
    title: str
    count: int


def reply(
    text: str = '{"title": "ok", "count": 1}',
    input_tokens: int = 100,
    output_tokens: int = 50,
    finish: str | None = "stop",
) -> CompletionResponse:
    return CompletionResponse(text, input_tokens, output_tokens, finish)


class FakeProvider(LlmProvider):
    """Plays back scripted replies (the last one repeats) and records every request."""

    def __init__(
        self, *script: CompletionResponse | Exception, supports_json_schema: bool = True
    ) -> None:
        self.supports_json_schema = supports_json_schema
        self.script = list(script) or [reply()]
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def config(budget: int = 200_000, **overrides: Any) -> ModelsConfig:
    data: dict[str, Any] = {
        "providers": {
            "meta": {"sdk": "openai", "base_url_env": "X_URL", "api_key_env": "X_KEY"},
        },
        "roles": {
            "analyzer": {
                "provider": "meta",
                "model": "muse-spark-1.3",
                "max_output_tokens": 4000,
                "reasoning_effort": "low",
            },
            "build_fixer": {
                "provider": "meta",
                "model": "muse-spark-1.3",
                "max_output_tokens": 4000,
                "reasoning_effort": "low",
            },
            "failure_explainer": {
                "provider": "meta",
                "model": "muse-ember-1.0",
                "max_output_tokens": 1000,
            },
            "unpriced": {"provider": "meta", "model": "mystery-1", "max_output_tokens": 500},
        },
        "budgets": {"max_tokens_per_run": budget},
        "pricing": {
            "muse-spark-1.3": {"input_per_mtok": 1.25, "output_per_mtok": 4.25},
            "muse-ember-1.0": {
                "input_per_mtok": 0.10,
                "output_per_mtok": 0.50,
                "long_context": {
                    "over_input_tokens": 200000,
                    "input_per_mtok": 0.30,
                    "output_per_mtok": 1.50,
                },
            },
        },
    }
    data.update(overrides)
    return ModelsConfig.model_validate(data)


def make_gateway(provider: FakeProvider, tmp_path: Path, *, budget: int = 200_000) -> LlmGateway:
    for role in ("analyzer", "build_fixer", "failure_explainer", "unpriced"):
        (tmp_path / role).mkdir(parents=True, exist_ok=True)
        for version in ("v1", "v2", "v3"):
            (tmp_path / role / f"{version}.md").write_text(f"You are the {role}. Be brief.")
    return LlmGateway(config(budget), lambda _name: provider, tmp_path)
