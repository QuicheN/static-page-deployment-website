import pytest

from app.orchestrator.states import (
    ALLOWED_TRANSITIONS,
    DEFAULT_NEXT,
    TERMINAL_STATES,
    InvalidTransitionError,
    State,
    check_transition,
)


def test_happy_path_is_allowed_end_to_end() -> None:
    state = State.CREATED
    while state != State.DONE:
        nxt = DEFAULT_NEXT[state]
        check_transition(state, nxt)
        state = nxt


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (State.CREATED, State.BUILDING),  # skipping steps
        (State.BUILDING, State.CLONING),  # going backwards
        (State.AWAITING_DEPLOY_APPROVAL, State.PROMOTING),  # skipping the preview
        (State.BUILDING, State.UNSUPPORTED),  # only analysis can mark a repo unsupported
    ],
)
def test_invalid_transitions_rejected(current: State, target: State) -> None:
    with pytest.raises(InvalidTransitionError):
        check_transition(current, target)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATES))
def test_terminal_states_have_no_exits(terminal: State) -> None:
    assert ALLOWED_TRANSITIONS[terminal] == frozenset()


def test_every_active_state_can_fail_or_cancel() -> None:
    for state, targets in ALLOWED_TRANSITIONS.items():
        if state not in TERMINAL_STATES:
            assert {State.FAILED, State.CANCELLED} <= targets
