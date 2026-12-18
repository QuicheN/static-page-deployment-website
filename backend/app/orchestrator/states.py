"""Run states and the allowed transitions between them (BUILD_PLAN.md section 1)."""

from enum import StrEnum


class State(StrEnum):
    CREATED = "CREATED"
    CLONING = "CLONING"
    ANALYZING = "ANALYZING"
    AWAITING_PLAN_APPROVAL = "AWAITING_PLAN_APPROVAL"
    APPLYING_FIXES = "APPLYING_FIXES"
    BUILDING = "BUILDING"
    LOCAL_CHECK = "LOCAL_CHECK"
    AWAITING_HOST = "AWAITING_HOST"
    AWAITING_DEPLOY_APPROVAL = "AWAITING_DEPLOY_APPROVAL"
    DEPLOYING_PREVIEW = "DEPLOYING_PREVIEW"
    LIVE_CHECK = "LIVE_CHECK"
    PROMOTING = "PROMOTING"
    OPENING_PR = "OPENING_PR"
    DONE = "DONE"
    FAILED = "FAILED"
    UNSUPPORTED = "UNSUPPORTED"
    CANCELLED = "CANCELLED"


class Gate(StrEnum):
    PLAN = "plan"
    HOST = "host"
    DEPLOY = "deploy"


TERMINAL_STATES = frozenset({State.DONE, State.FAILED, State.UNSUPPORTED, State.CANCELLED})

# The happy path, in order. Each state may move to the next one in the list.
_HAPPY_PATH = [
    State.CREATED,
    State.CLONING,
    State.ANALYZING,
    State.AWAITING_PLAN_APPROVAL,
    State.APPLYING_FIXES,
    State.BUILDING,
    State.LOCAL_CHECK,
    State.AWAITING_HOST,
    State.AWAITING_DEPLOY_APPROVAL,
    State.DEPLOYING_PREVIEW,
    State.LIVE_CHECK,
    State.PROMOTING,
    State.OPENING_PR,
    State.DONE,
]

DEFAULT_NEXT: dict[State, State] = dict(zip(_HAPPY_PATH, _HAPPY_PATH[1:], strict=False))

ALLOWED_TRANSITIONS: dict[State, frozenset[State]] = {
    s: frozenset({DEFAULT_NEXT[s], State.FAILED, State.CANCELLED})
    for s in _HAPPY_PATH
    if s in DEFAULT_NEXT
}
ALLOWED_TRANSITIONS[State.ANALYZING] |= {State.UNSUPPORTED}
for _terminal in TERMINAL_STATES:
    ALLOWED_TRANSITIONS[_terminal] = frozenset()

# Gates: the run waits in `GATE_STATE[gate]` and moves to `GATE_NEXT[gate]` once approved.
GATE_STATE: dict[Gate, State] = {
    Gate.PLAN: State.AWAITING_PLAN_APPROVAL,
    Gate.HOST: State.AWAITING_HOST,
    Gate.DEPLOY: State.AWAITING_DEPLOY_APPROVAL,
}
GATE_NEXT: dict[Gate, State] = {g: DEFAULT_NEXT[s] for g, s in GATE_STATE.items()}

# The step that runs while a run is in each active state. States not listed here
# (CREATED, AWAITING_*, terminal states) have no step and never have a job.
STEP_FOR_STATE: dict[State, str] = {
    State.CLONING: "clone",
    State.ANALYZING: "analyze",
    State.APPLYING_FIXES: "apply_fixes",
    State.BUILDING: "build",
    State.LOCAL_CHECK: "local_check",
    State.DEPLOYING_PREVIEW: "deploy_preview",
    State.LIVE_CHECK: "live_check",
    State.PROMOTING: "promote",
    State.OPENING_PR: "open_pr",
}
STATE_FOR_STEP: dict[str, State] = {name: s for s, name in STEP_FOR_STATE.items()}


class InvalidTransitionError(Exception):
    def __init__(self, current: State, target: State) -> None:
        super().__init__(f"invalid transition {current} -> {target}")
        self.current = current
        self.target = target


def check_transition(current: State, target: State) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(current, target)
