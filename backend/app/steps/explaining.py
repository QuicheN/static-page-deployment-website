"""Wraps a step so an `unknown` failure or a failed check comes with a plain-language explanation.

The explanation is added to the failed step's output under `explanation`. It can never change or
hide the failure: if the model is unavailable, over budget or answers badly, the original failure
is returned as it was.
"""

from dataclasses import replace
from typing import Any

import structlog

from app.agents.failure_explainer import EXPLAINED_CODES, explain_failure
from app.llm import LlmGateway
from app.orchestrator.registry import Fail, Step, StepContext, StepResult

log = structlog.get_logger()


class ExplainingStep:
    def __init__(self, inner: Step, gateway: LlmGateway) -> None:
        self.inner = inner
        self.gateway = gateway
        self.name = inner.name
        self.max_attempts = inner.max_attempts

    async def run(self, ctx: StepContext) -> StepResult:
        result = await self.inner.run(ctx)
        if isinstance(result, Fail) and result.error_code in EXPLAINED_CODES:
            return await self._explained(ctx, result)
        return result

    async def _explained(self, ctx: StepContext, failure: Fail) -> Fail:
        meter = self.gateway.meter(ctx.llm_tokens_used)
        if failure.usage is not None:
            meter.add(failure.usage)
        details: dict[str, Any] | None = failure.output
        try:
            explanation, _ = await explain_failure(
                self.gateway, meter, failure.error_code, self.name, failure.message, details
            )
        except Exception as exc:  # noqa: BLE001  (an explanation must never replace the failure)
            log.warning("failure_explainer_unavailable", step=self.name, error=type(exc).__name__)
            return replace(failure, usage=meter.snapshot() or failure.usage)
        return replace(
            failure,
            output={**(failure.output or {}), "explanation": explanation.model_dump()},
            usage=meter.snapshot(),
        )
