"""The OpenAI-compatible provider against a fake of Meta's Chat Completions API. The SDK uses
httpx2, so the fake is an httpx2 mock transport (respx only patches httpx)."""

import json
from collections.abc import Callable

import httpx2
import pytest

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm.providers.base import CompletionRequest
from app.llm.providers.openai_compat import OpenAICompatibleProvider

KEY = "test-key-abc123"
SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"}}}


def completion(content: str | None = '{"count": 1}', usage: dict | None = None, finish="stop"):
    body = {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "muse-spark-1.3",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content},
            }
        ],
    }
    if usage is not None:
        body["usage"] = usage
    return body


USAGE = {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160}


def provider(
    handler: Callable[[httpx2.Request], httpx2.Response], **kw
) -> tuple[OpenAICompatibleProvider, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(record))
    return (
        OpenAICompatibleProvider(
            base_url="https://api.meta.ai/v1", api_key=KEY, http_client=client, **kw
        ),
        seen,
    )


def request(reasoning_effort: str | None = "low") -> CompletionRequest:
    return CompletionRequest(
        model="muse-spark-1.3",
        messages=[
            {"role": "system", "content": "SECRET-PROMPT-ECHO sys"},
            {"role": "user", "content": "hello"},
        ],
        max_output_tokens=777,
        json_schema=SCHEMA,
        schema_name="Answer",
        reasoning_effort=reasoning_effort,
    )


async def test_sends_the_request_shape_meta_documents() -> None:
    p, seen = provider(lambda r: httpx2.Response(200, json=completion(usage=USAGE)))

    result = await p.complete(request())

    (sent,) = seen
    assert sent.method == "POST" and str(sent.url) == "https://api.meta.ai/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(sent.content)
    assert body["model"] == "muse-spark-1.3"
    assert body["max_completion_tokens"] == 777 and "max_tokens" not in body
    assert body["reasoning_effort"] == "low"
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "Answer", "schema": SCHEMA},
    }
    assert body["messages"][1] == {"role": "user", "content": "hello"}
    assert "temperature" not in body and "stop" not in body
    assert (result.text, result.input_tokens, result.output_tokens) == ('{"count": 1}', 120, 40)
    assert result.finish_reason == "stop"


async def test_without_structured_output_no_response_format_is_sent() -> None:
    p, seen = provider(
        lambda r: httpx2.Response(200, json=completion(usage=USAGE)), structured_output=False
    )
    assert p.supports_json_schema is False

    await p.complete(request())

    assert "response_format" not in json.loads(seen[0].content)


async def test_omits_reasoning_effort_when_the_role_has_none() -> None:
    p, seen = provider(lambda r: httpx2.Response(200, json=completion(usage=USAGE)))
    await p.complete(request(reasoning_effort=None))
    assert "reasoning_effort" not in json.loads(seen[0].content)


async def test_reports_a_cut_off_answer() -> None:
    p, _ = provider(lambda r: httpx2.Response(200, json=completion('{"co', USAGE, finish="length")))
    assert (await p.complete(request())).finish_reason == "length"


async def test_estimates_tokens_when_the_service_reports_no_usage() -> None:
    p, _ = provider(lambda r: httpx2.Response(200, json=completion("x" * 300)))
    result = await p.complete(request())
    assert result.output_tokens == 100 and result.input_tokens > 0


async def test_empty_content_is_returned_as_empty_text() -> None:
    p, _ = provider(lambda r: httpx2.Response(200, json=completion(None, USAGE)))
    assert (await p.complete(request())).text == ""


async def test_no_choices_is_an_error() -> None:
    body = completion(usage=USAGE) | {"choices": []}
    p, _ = provider(lambda r: httpx2.Response(200, json=body))
    with pytest.raises(IntegrationError):
        await p.complete(request())


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (401, IntegrationErrorCode.AUTH_EXPIRED, False),
        (402, IntegrationErrorCode.QUOTA_EXCEEDED, False),
        (403, IntegrationErrorCode.INVALID_CONFIG, False),
        (404, IntegrationErrorCode.INVALID_CONFIG, False),
        (400, IntegrationErrorCode.INVALID_CONFIG, False),
        (413, IntegrationErrorCode.INVALID_CONFIG, False),
        (429, IntegrationErrorCode.RATE_LIMITED, True),
        (500, IntegrationErrorCode.UNKNOWN, True),
        (503, IntegrationErrorCode.UNKNOWN, True),
    ],
)
async def test_http_errors_map_to_our_codes_without_echoing_the_body(
    status: int, code: IntegrationErrorCode, retryable: bool
) -> None:
    error = {"error": {"message": "SECRET-PROMPT-ECHO and " + KEY, "type": "x", "code": "y"}}
    p, _ = provider(lambda r: httpx2.Response(status, json=error))

    with pytest.raises(IntegrationError) as exc:
        await p.complete(request())

    assert exc.value.code is code and exc.value.retryable is retryable
    assert "SECRET-PROMPT-ECHO" not in str(exc.value) and KEY not in str(exc.value)


async def test_rate_limit_passes_retry_after_on() -> None:
    p, _ = provider(lambda r: httpx2.Response(429, headers={"Retry-After": "7"}, json={}))
    with pytest.raises(IntegrationError) as exc:
        await p.complete(request())
    assert exc.value.retry_after_seconds == 7


async def test_an_overloaded_service_passes_its_retry_after_on() -> None:
    p, _ = provider(lambda r: httpx2.Response(503, headers={"Retry-After": "60"}, json={}))
    with pytest.raises(IntegrationError) as exc:
        await p.complete(request())
    assert exc.value.retry_after_seconds == 60 and exc.value.retryable


async def test_the_sdk_does_not_retry_by_itself() -> None:
    calls = 0

    def handler(r: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(500, json={})

    p, _ = provider(handler)
    with pytest.raises(IntegrationError):
        await p.complete(request())
    assert calls == 1  # retrying is the step's decision


async def test_a_connection_failure_is_a_retryable_unknown_error() -> None:
    def handler(r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("boom with " + KEY)

    p, _ = provider(handler)
    with pytest.raises(IntegrationError) as exc:
        await p.complete(request())
    assert exc.value.code is IntegrationErrorCode.UNKNOWN and exc.value.retryable
    assert KEY not in str(exc.value)
