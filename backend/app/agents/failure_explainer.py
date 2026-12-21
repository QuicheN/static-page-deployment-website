"""The failure explainer agent: turns an unexpected failure or a failed browser check into a
plain-language explanation. It is used only for `unknown` errors and failed checks; every known
error type keeps its fixed message. It explains, it never acts."""

import json
from typing import Any

from pydantic import BaseModel, Field

from app.agents.common import untrusted
from app.llm import LlmGateway, Usage, UsageMeter

ROLE = "failure_explainer"
PROMPT_VERSION = "v1"

# Error codes worth a model's help. Everything else already has a clear, fixed message.
EXPLAINED_CODES = frozenset({"unknown", "local_check_failed", "live_check_failed"})


class Explanation(BaseModel):
    summary: str = Field(max_length=600)
    likely_cause: str = Field(max_length=800)
    what_you_can_do: list[str] = Field(default_factory=list, max_length=4)
    retry_may_help: bool = False


def build_messages(
    error_code: str, step_name: str, message: str, details: dict[str, Any] | None
) -> list[dict[str, str]]:
    parts = [
        f"Step: {step_name}\nError code: {error_code}\nOur message: {message[:500]}",
    ]
    if details:
        parts.append(
            untrusted(
                "failure details",
                json.dumps(details, default=str, indent=1),
                limit=3500,
                keep="tail",
            )
        )
    return [{"role": "user", "content": "\n\n".join(parts)}]


async def explain_failure(
    gateway: LlmGateway,
    meter: UsageMeter,
    error_code: str,
    step_name: str,
    message: str,
    details: dict[str, Any] | None,
) -> tuple[Explanation, Usage]:
    """Raises the gateway's errors. Callers must never let those hide the original failure."""
    return await gateway.run(
        ROLE,
        build_messages(error_code, step_name, message, details),
        Explanation,
        PROMPT_VERSION,
        meter=meter,
    )
