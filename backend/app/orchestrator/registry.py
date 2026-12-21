"""The Step protocol, step results and the registry that maps states to steps."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from app.llm.usage import Usage
from app.orchestrator.states import STATE_FOR_STEP, Gate, State

# Run columns a step may update through its result. Everything else is orchestrator-owned.
RUN_UPDATE_FIELDS = frozenset(
    {"commit_sha", "host", "site_name", "live_url", "error_code", "error_message"}
)


@dataclass(frozen=True)
class RunSnapshot:
    id: UUID
    user_id: UUID
    repo_full_name: str
    branch: str
    commit_sha: str | None
    host: str | None
    site_name: str | None
    live_url: str | None


@dataclass(frozen=True)
class StepContext:
    """Everything a step may read. Steps get no database session: they return proposals."""

    run: RunSnapshot
    step_name: str
    attempt: int  # n-th execution of this step in the run (grows when a step re-runs)
    job_attempt: int  # how many times this job has been claimed (retries and crashes)
    idempotency_key: str  # pass this to every external side effect
    outputs: Mapping[str, dict[str, Any]] = field(default_factory=dict)  # step name -> output
    approvals: Mapping[str, dict[str, Any]] = field(default_factory=dict)  # gate -> payload
    # Model tokens the run has used so far (all steps, all attempts), for the per-run budget.
    llm_tokens_used: int = 0


@dataclass(frozen=True)
class Next:
    """Step succeeded. `next_state` defaults to the next state on the happy path."""

    output: dict[str, Any] | None = None
    next_state: State | None = None
    artifact_keys: list[str] | None = None
    run_updates: dict[str, Any] | None = None
    usage: Usage | None = None  # model tokens and cost this step used, recorded on its row


@dataclass(frozen=True)
class WaitFor:
    """Step succeeded; the run waits for the user at `gate`."""

    gate: Gate
    output: dict[str, Any] | None = None
    artifact_keys: list[str] | None = None
    run_updates: dict[str, Any] | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class Retry:
    after_seconds: float | None = None  # None: exponential backoff
    reason: str = ""
    usage: Usage | None = None  # tokens spent before the retry still count


@dataclass(frozen=True)
class Fail:
    """The step failed for good. `output` and `artifact_keys` are recorded on the step row, so a
    failed build can still point at its logs."""

    error_code: str
    message: str
    output: dict[str, Any] | None = None
    artifact_keys: list[str] | None = None
    usage: Usage | None = None


StepResult = Next | WaitFor | Retry | Fail


class Step(Protocol):
    name: str
    max_attempts: int

    async def run(self, ctx: StepContext) -> StepResult: ...


class StepRegistry:
    def __init__(self) -> None:
        self._steps: dict[State, Step] = {}

    def register(self, step: Step) -> None:
        state = STATE_FOR_STEP.get(step.name)
        if state is None:
            raise ValueError(f"unknown step name {step.name!r}")
        if state in self._steps:
            raise ValueError(f"step already registered for {state}")
        self._steps[state] = step

    def for_state(self, state: State) -> Step | None:
        return self._steps.get(state)

    def has_step(self, state: State) -> bool:
        return state in self._steps
