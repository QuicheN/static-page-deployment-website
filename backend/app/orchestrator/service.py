"""Operations the API calls: create a run, submit an approval, cancel a run."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Approval, Job, Run, Step
from app.orchestrator.events import add_event
from app.orchestrator.states import GATE_NEXT, GATE_STATE, TERMINAL_STATES, Gate, State
from app.orchestrator.transitions import move_run


class ApprovalRejectedError(Exception):
    """The backend refused an approval. `code` is stable so the UI can show a clear message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def create_run(session: AsyncSession, user_id: UUID, repo_full_name: str, branch: str) -> Run:
    """Create a run and queue its first step. The caller commits."""
    run = Run(user_id=user_id, repo_full_name=repo_full_name, branch=branch, status="CREATED")
    session.add(run)
    await session.flush()
    add_event(session, run.id, "run_created", f"Run created for {repo_full_name}@{branch}")
    move_run(session, run, State.CLONING)
    return run


async def current_gate_attempt(session: AsyncSession, run_id: UUID) -> int:
    """The attempt of the latest finished step: the one that put the run at its current gate."""
    result = await session.execute(
        select(Step.attempt)
        .where(Step.run_id == run_id, Step.status == "succeeded")
        .order_by(Step.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none() or 0


async def submit_approval(
    session: AsyncSession,
    run_id: UUID,
    gate: Gate,
    step_attempt: int,
    payload: dict[str, Any],
    approved_by: UUID | None,
) -> Approval:
    """Record an approval and move the run on. The caller commits.

    Rejected unless the run is waiting at this gate and `step_attempt` matches the step
    attempt that put it there (so an approval for an outdated plan cannot be replayed).
    """
    run = (
        await session.execute(select(Run).where(Run.id == run_id).with_for_update())
    ).scalar_one_or_none()
    if run is None:
        raise ApprovalRejectedError("run_not_found", "Run not found.")
    if run.status != GATE_STATE[gate].value:
        raise ApprovalRejectedError(
            "not_awaiting_gate", f"Run is {run.status}, not waiting for the {gate.value} approval."
        )
    expected = await current_gate_attempt(session, run_id)
    if step_attempt != expected:
        raise ApprovalRejectedError(
            "stale_approval", "This approval is for an earlier version of the run. Reload it."
        )
    approval = Approval(
        run_id=run_id,
        gate=gate.value,
        step_attempt=step_attempt,
        payload=payload,
        approved_by=approved_by,
        approved_at=datetime.now(UTC),
    )
    session.add(approval)
    add_event(session, run_id, "approval_recorded", f"{gate.value} approved", {"gate": gate.value})
    move_run(session, run, GATE_NEXT[gate])
    return approval


async def cancel_run(session: AsyncSession, run_id: UUID) -> bool:
    """Cancel a run that is not finished. Returns False if it was already terminal."""
    run = (
        await session.execute(select(Run).where(Run.id == run_id).with_for_update())
    ).scalar_one_or_none()
    if run is None or State(run.status) in TERMINAL_STATES:
        return False
    move_run(session, run, State.CANCELLED)
    await session.execute(
        update(Job)
        .where(Job.run_id == run_id, Job.status.in_(("pending", "running")))
        .values(status="cancelled", locked_by=None, locked_until=None)
    )
    return True
