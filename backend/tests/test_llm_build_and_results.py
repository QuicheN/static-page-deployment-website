from decimal import Decimal
from pathlib import Path

import pytest

from app.core.config import Settings
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm import AgentOutputInvalid, BudgetExceeded, LlmConfigError, build_gateway
from app.llm.results import llm_error_result
from app.llm.usage import Usage, UsageMeter
from app.orchestrator.registry import Fail, Retry

from .llm_helpers import Answer, config

MSGS = [{"role": "user", "content": "hi"}]


def settings(**kw: str) -> Settings:
    return Settings.model_validate({"database_url": "postgresql+asyncpg://x/x", **kw})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("X_KEY", "X_URL", "MODEL_API_KEY", "MODEL_API_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def prompts(tmp_path: Path) -> Path:
    (tmp_path / "analyzer").mkdir()
    (tmp_path / "analyzer" / "v1.md").write_text("You are the analyzer.")
    return tmp_path


async def test_the_gateway_builds_without_a_key_and_fails_clearly_when_first_used(
    tmp_path: Path,
) -> None:
    gateway = build_gateway(settings(), config(), prompts(tmp_path))  # the app can start without it

    with pytest.raises(IntegrationError, match="X_KEY is not set") as exc:
        await gateway.run("analyzer", MSGS, Answer, "v1")

    assert exc.value.code is IntegrationErrorCode.INVALID_CONFIG


async def test_a_missing_base_url_with_no_default_is_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("X_KEY", "key-1234567")
    gateway = build_gateway(settings(), config(), prompts(tmp_path))
    with pytest.raises(IntegrationError, match="X_URL is not set"):
        await gateway.run("analyzer", MSGS, Answer, "v1")


def test_the_real_config_reads_the_key_from_settings_and_defaults_to_metas_url() -> None:
    gateway = build_gateway(settings(model_api_key="key-from-dotenv-1"))

    provider = gateway._provider("meta")  # noqa: SLF001 - checking what the factory built

    assert provider.supports_json_schema is True
    assert str(provider._client.base_url) == "https://api.meta.ai/v1/"  # type: ignore[attr-defined]  # noqa: SLF001


def test_a_base_url_override_wins_over_the_default() -> None:
    gateway = build_gateway(
        settings(model_api_key="key-from-dotenv-1", model_api_base_url="https://proxy.example/v1")
    )
    provider = gateway._provider("meta")  # noqa: SLF001
    assert str(provider._client.base_url) == "https://proxy.example/v1/"  # type: ignore[attr-defined]  # noqa: SLF001


def test_the_environment_wins_over_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_API_BASE_URL", "https://env.example/v1")
    gateway = build_gateway(
        settings(model_api_key="k-1234567", model_api_base_url="https://dotenv/v1")
    )
    provider = gateway._provider("meta")  # noqa: SLF001
    assert str(provider._client.base_url) == "https://env.example/v1/"  # type: ignore[attr-defined]  # noqa: SLF001


# ---- turning errors into step results -----------------------------------------------------


def spent(tokens: int = 150) -> UsageMeter:
    meter = UsageMeter()
    meter.add(Usage("muse-spark-1.3", "v1", tokens - 50, 50, Decimal("0.001")))
    return meter


def test_budget_exceeded_fails_the_step_and_keeps_the_usage() -> None:
    result = llm_error_result(BudgetExceeded(1000, 1000), spent())
    assert isinstance(result, Fail) and result.error_code == "budget_exceeded"
    assert result.usage is not None and result.usage.total_tokens == 150


def test_invalid_output_fails_the_step_with_a_plain_message() -> None:
    result = llm_error_result(AgentOutputInvalid("analyzer", "count: bad"), spent())
    assert isinstance(result, Fail) and result.error_code == "agent_output_invalid"
    assert "count: bad" not in result.message  # the detail is for logs, not for the user


def test_a_config_error_fails_with_its_own_message() -> None:
    result = llm_error_result(LlmConfigError("No prompt 'v9' for role 'analyzer'."), UsageMeter())
    assert isinstance(result, Fail) and result.error_code == "llm_config_error"
    assert result.usage is None  # no call was made


def test_rate_limits_and_outages_retry_with_the_services_delay() -> None:
    exc = IntegrationError(IntegrationErrorCode.RATE_LIMITED, "slow", retry_after_seconds=7)
    result = llm_error_result(exc, spent())
    assert isinstance(result, Retry) and result.after_seconds == 7 and result.usage is not None


@pytest.mark.parametrize(
    "code",
    [
        IntegrationErrorCode.AUTH_EXPIRED,
        IntegrationErrorCode.QUOTA_EXCEEDED,
        IntegrationErrorCode.INVALID_CONFIG,
    ],
)
def test_errors_that_will_not_pass_by_themselves_fail_the_step(code: IntegrationErrorCode) -> None:
    result = llm_error_result(IntegrationError(code, "no"), UsageMeter())
    assert isinstance(result, Fail) and result.error_code == code.value
