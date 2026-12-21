"""The LLM gateway: agents call a role by name and get back a validated Pydantic object.

Nothing outside this package knows which model or provider answers. The gateway
- loads the role's prompt (`prompts/{role}/{version}.md`) and sends it as the system message;
- asks for JSON that matches the output model (a JSON schema when the provider supports it,
  otherwise an instruction, then parses the reply);
- validates the answer, and on a bad answer retries once, telling the model what was wrong;
- keeps count of tokens and cost, and refuses to start a call once the run's budget is spent.
"""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm.config import ModelPrice, ModelsConfig, RoleConfig, load_models_config
from app.llm.errors import AgentOutputInvalid, BudgetExceeded, LlmConfigError
from app.llm.prompts import PROMPTS_DIR, load_prompt
from app.llm.providers.base import CompletionRequest, CompletionResponse, LlmProvider
from app.llm.usage import Usage, UsageMeter

log = structlog.get_logger()

Message = Mapping[str, str]
ProviderFactory = Callable[[str], LlmProvider]

MAX_ATTEMPTS = 2  # the first answer, and one retry that shows the model its mistake
_MILLION = Decimal(1_000_000)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


class LlmGateway:
    def __init__(
        self,
        config: ModelsConfig,
        provider_factory: ProviderFactory,
        prompts_dir: Path = PROMPTS_DIR,
    ) -> None:
        self.config = config
        self._factory = provider_factory
        self._providers: dict[str, LlmProvider] = {}
        self._prompts_dir = prompts_dir

    def meter(self, tokens_used_before: int = 0) -> UsageMeter:
        """A fresh meter for one step execution. Pass `ctx.llm_tokens_used`."""
        return UsageMeter(tokens_before=tokens_used_before)

    async def run[T: BaseModel](
        self,
        role: str,
        messages: Sequence[Message],
        output_model: type[T],
        prompt_version: str,
        *,
        meter: UsageMeter | None = None,
    ) -> tuple[T, Usage]:
        """Call a role. Returns the parsed answer and what this call used.

        Pass the step's `meter` to count the call towards the run's budget and to keep the total
        for the step row even if this raises. Raises `BudgetExceeded`, `AgentOutputInvalid`,
        `LlmConfigError` or `IntegrationError` (a failed call to the model service).
        """
        role_config = self.config.roles.get(role)
        if role_config is None:
            raise LlmConfigError(f"There is no role '{role}' in models.yaml.")
        meter = meter if meter is not None else UsageMeter()
        provider = self._provider(role_config.provider)
        system = load_prompt(role, prompt_version, self._prompts_dir)
        schema = output_model.model_json_schema()
        native = provider.supports_json_schema
        if not native:
            system = f"{system}\n\n{_json_instruction(schema)}"
        conversation: list[dict[str, str]] = [
            {"role": "system", "content": system},
            *({"role": m["role"], "content": m["content"]} for m in messages),
        ]

        spent_here = UsageMeter()
        last_problem = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            allowed = self._output_allowance(role_config, meter)  # raises BudgetExceeded
            response = await provider.complete(
                CompletionRequest(
                    model=role_config.model,
                    messages=conversation,
                    max_output_tokens=allowed,
                    json_schema=schema if native else None,
                    schema_name=output_model.__name__,
                    reasoning_effort=role_config.reasoning_effort,
                )
            )
            usage = self._usage(role_config, prompt_version, response)
            meter.add(usage)
            spent_here.add(usage)
            log.info(
                "llm_call",
                role=role,
                model=role_config.model,
                prompt_version=prompt_version,
                attempt=attempt,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=str(usage.cost_usd) if usage.cost_usd is not None else None,
            )
            try:
                parsed = _parse(response, output_model)
            except _BadAnswer as bad:
                last_problem = str(bad)
                log.warning(
                    "llm_answer_invalid", role=role, attempt=attempt, problem=last_problem[:300]
                )
                conversation += [
                    {"role": "assistant", "content": response.text[:2000]},
                    {
                        "role": "user",
                        "content": f"That answer was not accepted: {last_problem} "
                        "Reply again with only the corrected JSON.",
                    },
                ]
                continue
            total = spent_here.snapshot()
            assert total is not None
            return parsed, total
        raise AgentOutputInvalid(role, last_problem)

    # ---- internals ------------------------------------------------------------------------

    def _provider(self, name: str) -> LlmProvider:
        if name not in self._providers:
            self._providers[name] = self._factory(name)
        return self._providers[name]

    def _output_allowance(self, role: RoleConfig, meter: UsageMeter) -> int:
        """The most output this call may use: the role's cap, or what is left of the run's budget.
        Input tokens are not known before the call, so a call can still overshoot by its input."""
        limit = self.config.budgets.max_tokens_per_run
        remaining = limit - meter.tokens_in_run
        if remaining <= 0:
            raise BudgetExceeded(meter.tokens_in_run, limit)
        return min(role.max_output_tokens, remaining)

    def _usage(self, role: RoleConfig, prompt_version: str, response: CompletionResponse) -> Usage:
        return Usage(
            model=role.model,
            prompt_version=prompt_version,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            cost_usd=_cost(
                self.config.pricing.get(role.model), response.input_tokens, response.output_tokens
            ),
        )


class _BadAnswer(Exception):
    """The model's answer could not be used. The message is safe to show the model."""


def _parse[T: BaseModel](response: CompletionResponse, output_model: type[T]) -> T:
    if response.finish_reason == "length":
        raise _BadAnswer("The reply was cut off at the output limit. Keep it shorter.")
    text = response.text.strip()
    if not text:
        raise _BadAnswer("The reply was empty.")
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        return output_model.model_validate_json(text)
    except ValidationError as exc:
        # `include_input=False`: never repeat the model's (or the user's) text in the problem list.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'answer'}: {e['msg']}"
            for e in exc.errors(include_input=False)[:8]
        )
        raise _BadAnswer(f"It did not match the schema ({problems}).") from None


def _json_instruction(schema: dict[str, Any]) -> str:
    return (
        "Reply with only one JSON object that matches this JSON schema. "
        "No prose and no code fences.\n" + json.dumps(schema)
    )


def _cost(price: ModelPrice | None, input_tokens: int, output_tokens: int) -> Decimal | None:
    if price is None:
        return None
    rate_in, rate_out = price.input_per_mtok, price.output_per_mtok
    tier = price.long_context
    if tier is not None and input_tokens > tier.over_input_tokens:
        rate_in, rate_out = tier.input_per_mtok, tier.output_per_mtok
    cost = (Decimal(input_tokens) * rate_in + Decimal(output_tokens) * rate_out) / _MILLION
    return cost.quantize(Decimal("0.000001"))  # the steps table keeps six decimal places


# ---- building the gateway from settings ---------------------------------------------------


def build_gateway(
    settings: Settings,
    config: ModelsConfig | None = None,
    prompts_dir: Path = PROMPTS_DIR,
) -> LlmGateway:
    """The gateway for the running app. Providers are created on first use, so the app starts
    without a model key (nothing needs one until an agent runs)."""
    config = config or load_models_config()

    def factory(name: str) -> LlmProvider:
        # Imported here so the gateway module does not need the SDK to be importable in tests.
        from app.llm.providers.openai_compat import OpenAICompatibleProvider

        provider = config.providers[name]
        api_key = _env(provider.api_key_env, settings)
        if not api_key:
            raise IntegrationError(
                IntegrationErrorCode.INVALID_CONFIG,
                f"{provider.api_key_env} is not set. Add your model API key to .env.",
            )
        base_url = _env(provider.base_url_env, settings) or provider.default_base_url
        if not base_url:
            raise IntegrationError(
                IntegrationErrorCode.INVALID_CONFIG, f"{provider.base_url_env} is not set."
            )
        return OpenAICompatibleProvider(
            base_url=base_url, api_key=api_key, structured_output=provider.structured_output
        )

    return LlmGateway(config, factory, prompts_dir)


def _env(name: str, settings: Settings) -> str:
    """A setting by its environment-variable name. `.env` values live on Settings."""
    import os

    return os.environ.get(name) or str(getattr(settings, name.lower(), "") or "")
