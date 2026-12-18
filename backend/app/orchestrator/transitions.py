from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, Run
from app.orchestrator.events import add_event
from app.orchestrator.states import STEP_FOR_STATE, State, check_transition


def move_run(session: AsyncSession, run: Run, target: State) -> None:
    """Validate and apply a state change, emit its event, and enqueue the next step's job.

    The caller owns the transaction, so the state change, event and job commit together.
    """
    current = State(run.status)
    check_transition(current, target)
    run.status = target.value
    step_name = STEP_FOR_STATE.get(target)
    run.current_step = step_name
    add_event(
        session,
        run.id,
        "state_changed",
        f"{current.value} -> {target.value}",
        {"from": current.value, "to": target.value},
    )
    if step_name is not None:
        enqueue_job(session, run.id, step_name)


def enqueue_job(session: AsyncSession, run_id: UUID, step_name: str) -> None:
    session.add(Job(run_id=run_id, step_name=step_name, status="pending", attempts=0))
