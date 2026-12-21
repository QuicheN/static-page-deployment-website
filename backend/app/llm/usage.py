"""Token and cost bookkeeping. A step makes zero or more model calls; the meter adds them up so
the step row can record the total, including calls that failed validation (they cost money too)."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Usage:
    """What model calls used. `cost_usd` is None when the model has no price in models.yaml."""

    model: str | None
    prompt_version: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class UsageMeter:
    """Adds up usage across the model calls of one step execution.

    `tokens_before` is what earlier steps (and earlier attempts of this one) already used in the
    run, so the gateway can enforce the per-run budget without a database session.
    """

    def __init__(self, tokens_before: int = 0) -> None:
        self.tokens_before = tokens_before
        self.input_tokens = 0
        self.output_tokens = 0
        self.calls = 0
        self._cost: Decimal | None = Decimal(0)
        self._model: str | None = None
        self._prompt_version: str | None = None

    @property
    def tokens_spent(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def tokens_in_run(self) -> int:
        return self.tokens_before + self.tokens_spent

    def add(self, usage: Usage) -> None:
        self.calls += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self._model = usage.model
        self._prompt_version = usage.prompt_version
        # One call without a price makes the total unknown; a partial sum would mislead.
        self._cost = (
            None if usage.cost_usd is None or self._cost is None else self._cost + usage.cost_usd
        )

    def snapshot(self) -> Usage | None:
        """The total so far, or None if no model call was made."""
        if self.calls == 0:
            return None
        return Usage(
            model=self._model,
            prompt_version=self._prompt_version,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cost_usd=self._cost,
        )
