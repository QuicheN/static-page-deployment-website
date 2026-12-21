"""Turn gateway errors into step results, so an agent step can end like this:

    try:
        answer, usage = await gateway.run(..., meter=meter)
    except (LlmError, IntegrationError) as exc:
        return llm_error_result(exc, meter)

The result carries the tokens already spent (a failed or retried call still cost money).
"""

from app.integrations.errors import IntegrationError
from app.llm.errors import AgentOutputInvalid, BudgetExceeded, LlmConfigError, LlmError
from app.llm.usage import UsageMeter
from app.orchestrator.registry import Fail, Retry


def llm_error_result(exc: LlmError | IntegrationError, meter: UsageMeter) -> Fail | Retry:
    usage = meter.snapshot()
    if isinstance(exc, BudgetExceeded):
        return Fail(
            "budget_exceeded",
            "This run used up its AI budget, so it was stopped before spending more.",
            usage=usage,
        )
    if isinstance(exc, AgentOutputInvalid):
        return Fail(
            "agent_output_invalid",
            "The AI helper gave an answer we could not use, even after a second try.",
            usage=usage,
        )
    if isinstance(exc, LlmConfigError):
        return Fail("llm_config_error", str(exc), usage=usage)
    if isinstance(exc, IntegrationError):
        if exc.retryable:
            return Retry(after_seconds=exc.retry_after_seconds, reason=str(exc), usage=usage)
        return Fail(exc.code.value, str(exc), usage=usage)
    return Fail("llm_error", str(exc), usage=usage)
