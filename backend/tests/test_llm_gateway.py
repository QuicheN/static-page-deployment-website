from decimal import Decimal
from pathlib import Path

import pytest

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm.errors import AgentOutputInvalid, BudgetExceeded, LlmConfigError
from app.llm.usage import UsageMeter

from .llm_helpers import Answer, FakeProvider, make_gateway, reply

MSGS = [{"role": "user", "content": "Describe this repository."}]
BAD = '{"title": "x", "count": "not a number"}'


async def test_valid_answer_is_parsed_and_the_request_is_built_from_the_role(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(reply(input_tokens=1000, output_tokens=500))
    gateway = make_gateway(provider, tmp_path)

    parsed, usage = await gateway.run("analyzer", MSGS, Answer, "v1")

    assert parsed == Answer(title="ok", count=1)
    assert (usage.model, usage.prompt_version) == ("muse-spark-1.3", "v1")
    assert (usage.input_tokens, usage.output_tokens) == (1000, 500)
    assert usage.cost_usd == Decimal("0.003375")  # 1000 * 1.25/M + 500 * 4.25/M
    (request,) = provider.requests
    assert request.model == "muse-spark-1.3"
    assert request.max_output_tokens == 4000
    assert request.reasoning_effort == "low"
    assert request.messages[0] == {"role": "system", "content": "You are the analyzer. Be brief."}
    assert request.messages[1:] == MSGS
    assert request.schema_name == "Answer"
    assert request.json_schema is not None and "count" in request.json_schema["properties"]


async def test_invalid_then_valid_retries_once_and_tells_the_model_what_was_wrong(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(reply(BAD, 100, 50), reply(input_tokens=120, output_tokens=60))
    gateway = make_gateway(provider, tmp_path)
    meter = UsageMeter()

    parsed, usage = await gateway.run("analyzer", MSGS, Answer, "v1", meter=meter)

    assert parsed.count == 1
    assert len(provider.requests) == 2
    retry = provider.requests[1].messages
    assert retry[-2] == {"role": "assistant", "content": BAD}
    assert "count" in retry[-1]["content"] and "schema" in retry[-1]["content"]
    # Both calls are paid for: the returned usage and the meter both count them.
    assert (usage.input_tokens, usage.output_tokens) == (220, 110)
    assert (meter.input_tokens, meter.output_tokens, meter.calls) == (220, 110, 2)


async def test_two_bad_answers_raise_and_still_count_the_tokens_spent(tmp_path: Path) -> None:
    provider = FakeProvider(reply(BAD, 100, 50))
    gateway = make_gateway(provider, tmp_path)
    meter = UsageMeter()

    with pytest.raises(AgentOutputInvalid) as exc:
        await gateway.run("analyzer", MSGS, Answer, "v1", meter=meter)

    assert len(provider.requests) == 2  # the answer, and exactly one retry
    assert exc.value.role == "analyzer" and "count" in exc.value.detail
    assert meter.tokens_spent == 300


async def test_the_problem_shown_to_the_model_never_repeats_the_input(tmp_path: Path) -> None:
    secret = "SECRET-VALUE-9f3a"
    provider = FakeProvider(reply(f'{{"title": "t", "count": "{secret}"}}'), reply())
    await make_gateway(provider, tmp_path).run("analyzer", MSGS, Answer, "v1")

    assert secret not in provider.requests[1].messages[-1]["content"]


async def test_budget_already_spent_stops_before_calling_the_model(tmp_path: Path) -> None:
    provider = FakeProvider()
    gateway = make_gateway(provider, tmp_path, budget=10_000)

    with pytest.raises(BudgetExceeded) as exc:
        await gateway.run("analyzer", MSGS, Answer, "v1", meter=UsageMeter(tokens_before=10_000))

    assert (exc.value.used, exc.value.limit) == (10_000, 10_000)
    assert provider.requests == []


async def test_budget_spent_by_an_earlier_call_in_the_same_step_blocks_the_next(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(reply(input_tokens=600, output_tokens=500))
    gateway = make_gateway(provider, tmp_path, budget=1_000)
    meter = UsageMeter()

    await gateway.run("analyzer", MSGS, Answer, "v1", meter=meter)  # uses 1100 of 1000
    with pytest.raises(BudgetExceeded):
        await gateway.run("analyzer", MSGS, Answer, "v1", meter=meter)

    assert len(provider.requests) == 1


async def test_budget_is_checked_between_the_answer_and_its_retry(tmp_path: Path) -> None:
    provider = FakeProvider(reply(BAD, 900, 400), reply())
    gateway = make_gateway(provider, tmp_path, budget=1_000)

    with pytest.raises(BudgetExceeded):
        await gateway.run("analyzer", MSGS, Answer, "v1")

    assert len(provider.requests) == 1  # the retry was never sent


async def test_a_call_may_not_use_more_output_than_the_budget_has_left(tmp_path: Path) -> None:
    provider = FakeProvider()
    gateway = make_gateway(provider, tmp_path, budget=5_000)

    await gateway.run("analyzer", MSGS, Answer, "v1", meter=UsageMeter(tokens_before=3_000))

    assert provider.requests[0].max_output_tokens == 2_000  # not the role's 4000


async def test_an_answer_cut_off_at_the_output_limit_is_retried(tmp_path: Path) -> None:
    provider = FakeProvider(reply('{"title": "par', finish="length"), reply())

    parsed, _ = await make_gateway(provider, tmp_path).run("analyzer", MSGS, Answer, "v1")

    assert parsed.title == "ok"
    assert "cut off" in provider.requests[1].messages[-1]["content"]


async def test_an_empty_answer_is_retried(tmp_path: Path) -> None:
    provider = FakeProvider(reply(""), reply())
    parsed, _ = await make_gateway(provider, tmp_path).run("analyzer", MSGS, Answer, "v1")
    assert parsed.count == 1 and len(provider.requests) == 2


@pytest.mark.parametrize(
    "text",
    [
        '```json\n{"title": "t", "count": 2}\n```',
        'Here you go: {"title": "t", "count": 2} Hope that helps!',
        '{"title": "t", "count": 2}',
    ],
)
async def test_without_native_schema_support_the_gateway_asks_for_json_and_parses_it(
    tmp_path: Path, text: str
) -> None:
    provider = FakeProvider(reply(text), supports_json_schema=False)

    parsed, _ = await make_gateway(provider, tmp_path).run("analyzer", MSGS, Answer, "v1")

    assert parsed == Answer(title="t", count=2)
    request = provider.requests[0]
    assert request.json_schema is None
    system = request.messages[0]["content"]
    assert "You are the analyzer" in system and "JSON schema" in system and '"count"' in system


async def test_cost_uses_the_long_context_rate_for_every_token_over_the_threshold(
    tmp_path: Path,
) -> None:
    short = FakeProvider(reply(input_tokens=100_000, output_tokens=2_000))
    _, usage = await make_gateway(short, tmp_path).run("failure_explainer", MSGS, Answer, "v1")
    assert usage.cost_usd == Decimal("0.011000")  # 100k * 0.10/M + 2k * 0.50/M

    long = FakeProvider(reply(input_tokens=250_000, output_tokens=1_000))
    _, usage = await make_gateway(long, tmp_path).run("failure_explainer", MSGS, Answer, "v1")
    assert usage.cost_usd == Decimal("0.076500")  # 250k * 0.30/M + 1k * 1.50/M


async def test_a_model_without_a_price_records_tokens_but_no_cost(tmp_path: Path) -> None:
    meter = UsageMeter()
    _, usage = await make_gateway(FakeProvider(), tmp_path).run(
        "unpriced", MSGS, Answer, "v1", meter=meter
    )
    assert usage.cost_usd is None and usage.total_tokens == 150
    snapshot = meter.snapshot()
    assert snapshot is not None and snapshot.cost_usd is None and snapshot.input_tokens == 100


async def test_an_unknown_role_or_missing_prompt_is_a_config_error_and_calls_nothing(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    gateway = make_gateway(provider, tmp_path)

    with pytest.raises(LlmConfigError, match="no role 'nope'"):
        await gateway.run("nope", MSGS, Answer, "v1")
    with pytest.raises(LlmConfigError, match="No prompt 'v9'"):
        await gateway.run("analyzer", MSGS, Answer, "v9")

    assert provider.requests == []


async def test_a_failed_call_to_the_model_service_propagates_and_keeps_earlier_usage(
    tmp_path: Path,
) -> None:
    down = IntegrationError(IntegrationErrorCode.RATE_LIMITED, "slow down", retry_after_seconds=7)
    provider = FakeProvider(reply(BAD, 100, 50), down)
    meter = UsageMeter()

    with pytest.raises(IntegrationError) as exc:
        await make_gateway(provider, tmp_path).run("analyzer", MSGS, Answer, "v1", meter=meter)

    assert exc.value.retry_after_seconds == 7
    assert meter.tokens_spent == 150  # the first call was paid for


async def test_the_meter_sums_calls_and_snapshots_the_last_model(tmp_path: Path) -> None:
    gateway = make_gateway(FakeProvider(reply(input_tokens=10, output_tokens=5)), tmp_path)
    meter = gateway.meter(tokens_used_before=1_000)
    assert meter.snapshot() is None

    await gateway.run("analyzer", MSGS, Answer, "v1", meter=meter)
    await gateway.run("failure_explainer", MSGS, Answer, "v1", meter=meter)

    snap = meter.snapshot()
    assert snap is not None and snap.model == "muse-ember-1.0" and snap.total_tokens == 30
    assert meter.tokens_in_run == 1_030
