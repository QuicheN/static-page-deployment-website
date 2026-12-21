"""The one interface every model provider implements. The gateway only knows this."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompletionRequest:
    model: str
    messages: list[dict[str, str]]  # [{"role": "system"|"user"|"assistant", "content": "..."}]
    max_output_tokens: int  # reasoning tokens count against this on some models
    json_schema: dict[str, Any] | None = None  # set only when the provider supports it
    schema_name: str = "response"
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class CompletionResponse:
    text: str
    input_tokens: int
    output_tokens: int  # includes reasoning tokens, which are billed as output
    finish_reason: str | None = None  # "length" means the answer was cut off


class LlmProvider(ABC):
    #: Whether `complete` can force the answer to match a JSON schema.
    supports_json_schema: bool = False

    @abstractmethod
    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Make one model call. Failures raise `IntegrationError`; no tokens or keys in messages."""
