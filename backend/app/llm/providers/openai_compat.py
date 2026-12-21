"""An OpenAI-compatible Chat Completions provider, used for Meta's Model API.

Checked against Meta's docs on 2026-12-21 (https://dev.meta.ai/docs/):
- base URL https://api.meta.ai/v1, `Authorization: Bearer <key>`;
- structured output: `response_format={"type": "json_schema", "json_schema": {"name", "schema"}}`,
  and the JSON arrives as a string in `choices[0].message.content`;
- the output cap is `max_completion_tokens`, and reasoning tokens count against it;
- `usage` has `prompt_tokens` and `completion_tokens` (reasoning tokens are included in the latter);
- `reasoning_effort` is a top-level field; `temperature`, `top_p` and `stop` are left alone.
"""

import httpx2
import openai
from openai import AsyncOpenAI

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm.providers.base import CompletionRequest, CompletionResponse, LlmProvider

DEFAULT_TIMEOUT_SECONDS = 120.0


class OpenAICompatibleProvider(LlmProvider):
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        structured_output: bool = True,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.supports_json_schema = structured_output
        # No SDK retries: whether and when to retry is the calling step's decision (a Retry result).
        self._client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            max_retries=0,
            timeout=timeout,
            http_client=http_client,
        )

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        extra: dict[str, object] = {}
        if request.reasoning_effort:
            # Sent as a raw field: the SDK's own type does not list every value Meta accepts.
            extra["reasoning_effort"] = request.reasoning_effort
        try:
            if request.json_schema is not None and self.supports_json_schema:
                response = await self._client.chat.completions.create(
                    model=request.model,
                    messages=request.messages,  # type: ignore[arg-type]
                    max_completion_tokens=request.max_output_tokens,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {"name": request.schema_name, "schema": request.json_schema},
                    },
                    extra_body=extra or None,
                )
            else:
                response = await self._client.chat.completions.create(
                    model=request.model,
                    messages=request.messages,  # type: ignore[arg-type]
                    max_completion_tokens=request.max_output_tokens,
                    extra_body=extra or None,
                )
        except openai.APIStatusError as exc:
            raise _status_error(exc) from None
        except (openai.APITimeoutError, openai.APIConnectionError):
            raise IntegrationError(
                IntegrationErrorCode.UNKNOWN, "The model service could not be reached."
            ) from None
        except openai.OpenAIError:
            raise IntegrationError(
                IntegrationErrorCode.UNKNOWN, "The model service gave an unusable answer."
            ) from None

        if not response.choices:
            raise IntegrationError(
                IntegrationErrorCode.UNKNOWN, "The model service returned no answer."
            )
        choice = response.choices[0]
        text = choice.message.content or ""
        if response.usage is not None:
            input_tokens, output_tokens = (
                response.usage.prompt_tokens,
                response.usage.completion_tokens,
            )
        else:
            # No usage reported: estimate, so the budget still counts something.
            input_tokens = sum(len(m["content"]) for m in request.messages) // 3
            output_tokens = len(text) // 3
        return CompletionResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            finish_reason=choice.finish_reason,
        )


def _status_error(exc: openai.APIStatusError) -> IntegrationError:
    """Map an HTTP error to our codes. Messages are ours, never the response body, which could
    echo parts of the prompt (the user's code)."""
    status = exc.status_code
    if status == 401:
        return IntegrationError(
            IntegrationErrorCode.AUTH_EXPIRED,
            "The model API key was rejected. Check MODEL_API_KEY.",
        )
    if status == 402:
        return IntegrationError(
            IntegrationErrorCode.QUOTA_EXCEEDED, "The model account has no credit left."
        )
    if status == 403:
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG,
            "The model API key is not allowed to use this model.",
        )
    if status == 404:
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG, "The model named in models.yaml was not found."
        )
    if status in (400, 413, 422):
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG, f"The model API rejected the request ({status})."
        )
    retry_after = _retry_after(exc)
    if status == 429:
        return IntegrationError(
            IntegrationErrorCode.RATE_LIMITED,
            "The model API is limiting requests.",
            retry_after_seconds=retry_after,
        )
    return IntegrationError(
        IntegrationErrorCode.UNKNOWN,
        f"The model API had a problem ({status}).",
        retry_after_seconds=retry_after,
    )


def _retry_after(exc: openai.APIStatusError) -> float | None:
    value = exc.response.headers.get("retry-after")
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None
